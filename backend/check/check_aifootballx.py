"""AIfootballX regression suite. Run: python -m backend.check.check_aifootballx."""

import unittest
import pytest
import json
from backend.build.build_aifootballx import (
    bind_existing_documents,
    compare,
    read_sql,
    validate_sql_facts,
    validate_rating,
    encode,
    match_target_scope,
    validate_aggregate_links,
    build_details,
    TEAM_COLUMNS,
    field_rule,
    type_compatible,
    rating_input,
    PLAYER_COLUMNS,
)
from backend.system.system_aifootballx import (
    numeric_player_id,
    resolve_team_code,
    season_label,
    tactic_projection,
    tactic_record_ids,
    build_preview,
    bucket,
    dotted_date,
    grade,
    history,
    intervals,
    manager_projection,
    pitch_coordinate,
    player_game_type,
    select_contract,
    source_records,
    rating_display,
    truncate_rating,
    PLAYER_MST_KPI,
    LEGACY_PREDICTION_BASELINES,
    build_aggregates,
    rounded,
    JobStore,
    DeliveryService,
    decide_merge,
    validate_document,
    FirestoreWriter,
    plan_new_season,
    season_player,
)
from copy import deepcopy
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.system import system_aifootballx as delivery
from backend.system.system_firestore import BackendError, CurrentUser, JpdDidData, resolve_contract_duplicates
from backend.api import api_aifootballx
from backend.system.system_kpi_rules import (
    calculate_kpis,
    KpiRecord,
    calculate_team_kpi_5min,
    reviewed_records,
    approved_path_difference,
    rating_two_decimals,
    APPROVED_RAW_EXCLUSIONS,
    approved_apx_difference,
)
from datetime import datetime, timezone
from backend.build.build_match_kpis import _team_differences, BuildMatchKpis
from backend.system.system_schema import RecordingKpi
from backend.build.build_match_rating import BuildMatchRating

# ==========================================================================
# aggregates
# ==========================================================================


def aggregate_fixture():
    items, codes, slots = [], [], {}
    for number in range(1, 21):
        team = f'T{number:02}'
        codes.append({'data': {'TCODE': team, 'PlSeason': '2024-2025', 'IDX_NAME': f'IDX{number}',
                               'No': number * 100, 'Team Code': number, 'POSITION': 21 - number,
                               '구단(약자)': f'T{number:02}', 'FC Name(한글)': f'Team {number}',
                               'Full Name': f'Team {number}', '구단코드': number + 100}})
        slots[str(number)] = {'codeTeamCode': number}
    for n in range(1, 11):
        match = {'seasonId': '20242025', 'leagueId': 'EPL', 'round': 1, 'date': '2024.08.12',
                 'homeTeamId': f'T{n * 2 - 1:02}', 'awayTeamId': f'T{n * 2:02}', 'score': {'home': 1, 'away': 0}}
        for side, number in [('H', n * 2 - 1), ('A', n * 2)]:
            goals = 1 if side == 'H' else 0
            kpi = {'TAP': 50, 'DAP': 40, 'TTP': 5, 'DTP': 2, 'BAP': 4, 'DTB': 2, 'DTM': 1,
                   'DTA': 2, 'DTS': 3, 'SHOT': 3, 'ASR': .75, 'SSR': goals / 3, 'GOAL': goals, 'OG': 0}
            items.append({'match_id': f'20242024fixture{n:04}', 'match': deepcopy(match), 'side': side,
                          'recording': {'status': 'final', 'teamId': f'T{number:02}', 'kpi': kpi,
                                        'kpiVersion': 1, 'ratingBasedOn': 1, 'teamRating': {'jmx': 50 + number}}})
    return items, codes, {'seasonSlotMappings': {'2024-2025': {'cavgSlotToCodeTeamCodeMapping': slots,
        'rankSlotToCodeTeamCodeMapping': {str(n): {'rankSlot': n, 'codeTeamCode': n} for n in range(1, 21)}}}}


def docs(result, collection):
    return [d['data'] for d in result['documents'] if d['collection'] == collection]


def hybrid_source_fixture():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    numbers = delivery.round_fixture_numbers(fixtures)
    aggregate = build_aggregates(items, codes, slots, fixture_numbers=numbers)
    target = {col: [] for col in delivery.AGGREGATES}
    target['dMST'] = []
    for d in aggregate['documents']:
        target[d['collection']].append({'id': d['document_id'], 'data': deepcopy(d['data'])})
    for i in items:
        kpi = i['recording']['kpi']
        team = i['recording']['teamId']
        number = numbers[i['match_id']]
        data = {'gm_id': i['match_id'], 'PlSeason': '2024-2025', 'gm_round': 1,
                't_code': team, 'IDX_CODE': resolve_team_code(codes, '2024-2025', team)['IDX_CODE'],
                'H-A': i['side'], 'Match': number * 2 - (1 if i['side'] == 'H' else 0),
                'gm_date': '2024.08.12', 'JMX': rounded(i['recording']['teamRating']['jmx'], 1),
                'OG': kpi['OG'], **{dest: kpi[source] for dest, source in delivery.KPI_ALIASES.items()}}
        data = delivery.delivery_payload('dMST', data)
        target['dMST'].append({'id': 'sql-' + team, 'data': data})
    return items, codes, slots, fixtures, target


def test_hybrid_nine_sql_and_one_did_rebuilds_twenty_team_totals_once():
    items, codes, slots, fixtures, target = hybrid_source_fixture()
    selected = deepcopy(items[10:12])  # Fixture 6; slots 1/2 already belong to SQL.
    for i in selected:
        i['recording']['teamRating']['jmx'] += 10
    original = deepcopy(target)
    merged, context, numbers, info = delivery.merge_aggregate_sources(
        [fixtures[5]], selected, target, codes, '20242025', 'auto')
    assert info == {'requested': 'auto', 'detected': 'hybrid', 'didMatches': 1,
                    'sqlMatches': 9, 'didReplacedMatches': 1,
                    'policy': 'DID wins per fixture; rebuild totals once'}
    assert len(merged) == 20 and len(context) == 10 and numbers[selected[0]['match_id']] == 6
    result = build_aggregates(merged, codes, slots, fixture_numbers=numbers)
    assert result['complete'], result['errors']
    assert delivery.validate_aggregate_links(result, merged, codes, slots, fixture_numbers=numbers)['passed']
    assert docs(result, 'rAVG')[0]['MH6-IDX'] == 71
    assert docs(result, 'rAVG')[0]['MA6-IDX'] == 72
    assert docs(result, 'cAVG')[0]['R-AVG'] == 61.5
    assert docs(result, 'sAVG')[0]['AI Rating'] == 61.5
    assert len(docs(result, 'mMST')) == 10 and len(docs(result, 'pMST')) == 20
    assert target == original  # No source mutation, including source SQL ratings.
    again = delivery.merge_aggregate_sources([fixtures[5]], selected, target, codes, '20242025', 'auto')
    assert again == (merged, context, numbers, info)


def test_hybrid_can_add_a_did_fixture_absent_from_sql_without_renumbering_other_games():
    items, codes, slots, fixtures, target = hybrid_source_fixture()
    mid = fixtures[5]['id']
    target['dMST'] = [r for r in target['dMST'] if r['data']['gm_id'] != mid]
    target['pMST'] = [r for r in target['pMST'] if r['data']['t_code'] not in ('T11', 'T12')]
    merged, _, numbers, info = delivery.merge_aggregate_sources(
        [fixtures[5]], items[10:12], target, codes, '20242025', 'hybrid')
    assert len(merged) == 20 and numbers[mid] == 6 and info['didReplacedMatches'] == 0
    assert docs(build_aggregates(merged, codes, slots, fixture_numbers=numbers), 'mMST')[5]['Match-No'] == 6


def test_auto_did_only_uses_the_existing_calculation_without_sql_stats():
    items, codes, slots, fixtures, target = hybrid_source_fixture()
    # Inconsistent old SQL values cannot override a complete final DID source.
    for row in target['pMST']:
        row['data']['gi_score'] = -999
    merged, _, numbers, info = delivery.merge_aggregate_sources(fixtures, items, target, codes, '20242025', 'auto')
    assert info['detected'] == 'did_only' and info['sqlMatches'] == 0
    assert build_aggregates(merged, codes, slots, fixture_numbers=numbers) == build_aggregates(items, codes, slots, fixture_numbers=numbers)
    empty = delivery.merge_aggregate_sources(fixtures, items, {}, codes, '20242025', 'did_only')
    assert empty[0] == items and empty[3]['sqlMatches'] == 0


@pytest.mark.parametrize('issue', ['duplicate_slot', 'wrong_gm_id', 'wrong_side', 'wrong_round',
                                  'missing_half', 'rating_missing', 'rating_disagrees', 'pmst_identity',
                                  'mmst_missing', 'legacy_unplayed', 'pmst_kpi', 'mmst_kpi', 'mmst_date'])
def test_hybrid_conflicts_and_incomplete_sql_fail_before_payloads(issue):
    items, codes, _, fixtures, target = hybrid_source_fixture()
    row = target['dMST'][0]['data']
    if issue == 'duplicate_slot': target['dMST'][2]['data']['Match'] = row['Match']
    elif issue == 'wrong_gm_id': target['dMST'][10]['data']['gm_id'] = 'different-game'
    elif issue == 'wrong_side': row['H-A'] = 'A'
    elif issue == 'wrong_round': target['dMST'][10]['data']['gm_round'] = 2
    elif issue == 'missing_half': target['dMST'].pop(0)
    elif issue == 'rating_missing': target['pMST'][0]['data'].pop('gi_score')
    elif issue == 'rating_disagrees': target['pMST'][0]['data']['gi_score'] += 5
    elif issue == 'pmst_identity': target['pMST'][0]['data']['Match'] = 20
    elif issue == 'mmst_missing': target['mMST'].pop(0)
    elif issue == 'legacy_unplayed': row['gi_tmp'] = 0
    elif issue == 'pmst_kpi': target['pMST'][0]['data']['DAP'] += 1
    elif issue == 'mmst_kpi': target['mMST'][0]['data']['H-DAP'] += 1
    elif issue == 'mmst_date': target['mMST'][0]['data']['M_date'] = '2024.08.13'
    with pytest.raises(BackendError):
        delivery.merge_aggregate_sources([fixtures[5]], items[10:12], target, codes, '20242025', 'auto')


def test_explicit_did_only_refuses_missing_sql_upload_fixtures():
    items, codes, _, fixtures, target = hybrid_source_fixture()
    with pytest.raises(BackendError, match='DID-only source coverage is incomplete'):
        delivery.merge_aggregate_sources([fixtures[5]], items[10:12], target, codes, '20242025', 'did_only')


def test_number_allocation_preserves_native_gm_number_with_only_one_registered_fixture():
    fixture = {'id': '20262027eplj2rgn13na28rd2b8q0107',
               'data': {'seasonId': '20262027', 'round': 11, 'homeTeamId': 'H', 'awayTeamId': 'A'}}
    assert delivery.resolve_fixture_numbers([fixture], [], '20262027') == {fixture['id']: 7}


def capture_batch_documents(source, paths, other_documents=lambda paths: {}):
    """Fake clients still serve recording snapshots through the real batch reader."""
    paths = list(paths)
    recordings = [p for p in paths if p.startswith('matches/')]
    return {**delivery.SourceCapture.get_many(source, recordings),
            **other_documents([p for p in paths if not p.startswith('matches/')])}


@pytest.mark.parametrize('legacy_excel', [False, True])
@pytest.mark.parametrize('fractional_ratings', [False, True])
def test_hybrid_capture_one_fixture_generates_complete_round_and_retry_is_unchanged(tmp_path, legacy_excel, fractional_ratings):
    items, codes, slots, fixtures, existing = hybrid_source_fixture()
    if fractional_ratings:
        # Existing SQL stores more precision than the payload; fixture 6 will
        # arrive later from DID. Keep an actual rounding/truncation boundary.
        for item in items:
            item['recording']['teamRating']['jmx'] = 77.55888
        original_dmst = existing['dMST']
        existing = {'dMST': [], 'code': [{'id': str(n), **r} for n, r in enumerate(codes)]}
        for doc in build_aggregates(items, codes, slots)['documents']:
            existing.setdefault(doc['collection'], []).append(
                {'id': doc['document_id'], 'data': deepcopy(doc['data'])})
        for item in items:
            team = item['recording']['teamId']
            row = deepcopy(next(r for r in original_dmst if r['data']['t_code'] == team))
            row['data']['JMX'] = 77.6
            existing['dMST'].append(row)
        for row in existing['pMST']:
            row['data']['gi_score'] = 77.55888
    mid = fixtures[5]['id']
    selected = deepcopy(items[10:12])
    for i in selected:
        i['recording']['teamRating']['jmx'] += 10
    existing['dMST'] = [r for r in existing['dMST'] if r['data']['gm_id'] != mid]
    existing['pMST'] = [r for r in existing['pMST'] if r['data']['t_code'] not in ('T11', 'T12')]
    existing['mMST'] = [r for r in existing['mMST'] if r['data']['H-Code'] != 'T11']
    if legacy_excel:
        for col in ('dMST', 'pMST', 'mMST'):
            for row in existing[col]:
                row['data'].pop('gm_id', None)
    source = object.__new__(delivery.SourceCapture)
    source.documents = {}; source.queries = []
    heads = {f'matches/{mid}/recordings/{i["side"]}': i['recording'] for i in selected}
    source.did = SimpleNamespace(document=lambda p: SimpleNamespace(path=p), get_all=lambda refs, **kwargs: [
        SimpleNamespace(reference=r, exists=True, update_time=SimpleNamespace(isoformat=lambda: 'v1'),
                        to_dict=lambda path=r.path: heads[path]) for r in refs])
    source.target = object()
    source.rows = lambda client, path, *args, **kwargs: (
        [fixtures[5]] if client is source.did else
        existing.get('code', [{'id': str(n), **r} for n, r in enumerate(codes)]) if path == 'code' else
        existing.get(path, []))
    source.get_many = lambda paths: capture_batch_documents(source, paths)
    slot_file = tmp_path / 'slots.json'
    slot_file.write_text(json.dumps(slots), encoding='utf-8')
    scope = {'seasonId': '20242025', 'mode': 'aggregates', 'matchId': mid, 'sourceMode': 'auto'}
    report, _ = source.capture(scope, slot_file)
    assert report['validation_passed'], report['errors']
    assert report['sourceSelection']['sqlMatches'] == 9
    assert report['aggregate_status'] == 'ready'
    assert len(docs(report, 'pMST')) == 2 and len(docs(report, 'mMST')) == 1
    assert docs(report, 'mMST')[0]['Match-No'] == 6
    assert docs(report, 'cAVG')[0]['R-AVG'] == (78.5 if fractional_ratings else 61.5)
    assert docs(report, 'rAVG')[0]['MH6-IDX'] == (87.5 if fractional_ratings else 71)
    for doc in report['documents']:
        rows = existing.setdefault(doc['collection'], [])
        rows[:] = [r for r in rows if r['id'] != doc['document_id']]
        rows.append({'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    again, _ = source.capture({**scope, 'latest': True}, slot_file)
    assert again['validation_passed'], again['errors']
    assert again['documents'] == []
    # A correction replaces the old fact instead of incrementing prior totals.
    for i in selected:
        i['recording']['teamRating']['jmx'] += 10
    corrected, _ = source.capture(scope, slot_file)
    assert corrected['validation_passed'], corrected['errors']
    assert docs(corrected, 'cAVG')[0]['R-AVG'] == (79.5 if fractional_ratings else 62.5)


def test_aggregate_rating_inputs_are_truncated_before_averages_and_final_validation():
    items, codes, slots = aggregate_fixture()
    for item in items:
        item['recording']['teamRating']['jmx'] = 77.55888
    original = deepcopy(items)
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    numbers = delivery.round_fixture_numbers(fixtures)
    generated = build_aggregates(items, codes, slots, fixture_numbers=numbers)
    assert {r['gi_score'] for r in docs(generated, 'pMST')} == {77.55}
    assert {r['HA-avg'] for r in docs(generated, 'mMST')} == {77.55}
    assert docs(generated, 'sAVG')[0]['AI Rating'] == 77.5
    expected_rank = deepcopy(docs(generated, 'rank')[0])
    delivery.complete_scheduled_aggregates(generated, fixtures, codes, slots, {}, items,
                                         fixture_numbers=numbers)
    actual_rank = docs(generated, 'rank')[0]
    assert actual_rank['Season'] == expected_rank['Season'] == 77.6
    assert actual_rank['S_Avg'] == expected_rank['S_Avg'] == 77.6
    assert validate_aggregate_links(generated, items, codes, slots, fixture_numbers=numbers)['passed']
    actual_rank['Season'] = 77.5
    assert not validate_aggregate_links(generated, items, codes, slots, fixture_numbers=numbers)['passed']
    assert items == original  # Stored DID RATING precision is untouched.


@pytest.mark.parametrize('sql_count', [0, 3])
@pytest.mark.parametrize('history', [False, True])
@pytest.mark.parametrize('legacy_defaults', [False, True])
def test_progressive_aggregates_keep_defaults_add_inputs_and_are_idempotent(tmp_path, sql_count, history, legacy_defaults):
    base, codes, slots, first_fixtures, sql = hybrid_source_fixture()
    number = 2 if history else 1
    current = deepcopy(base)
    for index, item in enumerate(current):
        item['match_id'] += '-current'
        item['match']['round'] = number
        item['recording']['teamRating']['jmx'] = 70.123456 + index / 100
    current_fixtures = [{'id': i['match_id'], 'data': i['match']} for i in current if i['side'] == 'H']
    fixtures = (first_fixtures if history else []) + current_fixtures
    numbers = delivery.round_fixture_numbers(fixtures)
    block = slots['seasonSlotMappings']['2024-2025']
    defaults = delivery.round_default_documents(current_fixtures, codes, block['cavgSlotToCodeTeamCodeMapping'], {},
        rank_slots=block['rankSlotToCodeTeamCodeMapping'], fixture_numbers=numbers)
    existing = deepcopy(sql) if history else {}
    existing['code'] = [{'id': str(n), **r} for n, r in enumerate(codes)]
    for doc in defaults:
        data = deepcopy(doc['data'])
        if legacy_defaults:
            data.pop('didUnplayed', None)
        existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': data})
    uploaded = current[-sql_count * 2:] if sql_count else []
    uploaded_teams = {i['recording']['teamId'] for i in uploaded}
    sql_generated = build_aggregates((base if history else []) + current, codes, slots, fixture_numbers=numbers)
    for doc in sql_generated['documents']:
        col, data = doc['collection'], doc['data']
        if col not in ('pMST', 'mMST') or data.get('gm_round', data.get('Round')) != number:
            continue
        if (data.get('t_code') if col == 'pMST' else data.get('H-Code')) not in uploaded_teams:
            continue
        key = delivery.aggregate_key(col, data)
        existing[col] = [r for r in existing[col] if delivery.aggregate_key(col, r['data']) != key]
        existing[col].append({'id': doc['document_id'], 'data': deepcopy(data)})
    for item in uploaded:
        old = deepcopy(next(r for r in sql['dMST'] if r['data']['t_code'] == item['recording']['teamId']))
        old['id'] += '-current'
        old['data'].update(gm_id=item['match_id'], gm_round=number,
                           JMX=delivery.rounded(item['recording']['teamRating']['jmx'], 1))
        existing['dMST'] = [r for r in existing['dMST'] if not (
            r['data']['gm_round'] == number and r['data']['t_code'] == old['data']['t_code'])]
        existing['dMST'].append(old)
    source = object.__new__(delivery.SourceCapture)
    source.documents = {}; source.queries = []
    heads = {}
    source.did = SimpleNamespace(document=lambda p: SimpleNamespace(path=p), get_all=lambda refs, **kwargs: [
        SimpleNamespace(reference=r, exists=r.path in heads, update_time=SimpleNamespace(isoformat=lambda: 'v1'),
                        to_dict=lambda path=r.path: heads.get(path, {})) for r in refs])
    source.target = object()
    source.rows = lambda client, path, *a, **kw: deepcopy(fixtures if client is source.did else existing.get(path, []))
    source.get_many = lambda paths: capture_batch_documents(source, paths)
    slot_file = tmp_path / 'slots.json'; slot_file.write_text(json.dumps(slots), encoding='utf-8')
    scope = {'seasonId': '20242025', 'mode': 'aggregates', 'roundFrom': number, 'roundTo': number, 'sourceMode': 'auto'}
    for did_count in [2, 4, 10 - sql_count]:
        chosen = current[:did_count * 2]
        heads.update({f'matches/{i["match_id"]}/recordings/{i["side"]}': i['recording'] for i in chosen})
        report, _ = source.capture(scope, slot_file)
        assert report['validation_passed'], report['errors']
        assert report['sourceSelection']['pendingMatches'] == 10 - sql_count - did_count
        real = chosen + uploaded
        assert docs(report, 'cAVG')[0]['R-AVG'] == truncate_rating(delivery.precise_mean([
            truncate_rating(i['recording']['teamRating']['jmx'], 2) for i in real]))
        assert docs(report, 'sAVG')[0]['DAP'] == 40  # Defaults never dilute the mean.
        assert sum(bool(r.get('didUnplayed')) for r in docs(report, 'pMST')) == (10 - sql_count - did_count) * 2
        rank = docs(report, 'rank')[0]
        for item in real:
            code = delivery.resolve_team_code(codes, '2024-2025', item['recording']['teamId'])
            slot = delivery.rank_slot_for_team(slots, '2024-2025', code['team_code_number'])
            expected_points = (6 if history else 3) if item['side'] == 'H' else 0
            assert rank[f'WTT{slot}'] == expected_points
        for doc in report['documents']:
            rs = existing.setdefault(doc['collection'], [])
            rs[:] = [r for r in rs if r['id'] != doc['document_id']]
            rs.append({'id': doc['document_id'], 'data': deepcopy(doc['data'])})
        again, _ = source.capture({**scope, 'latest': True}, slot_file)
        assert again['validation_passed'] and not again['documents'], again['errors']


@pytest.mark.parametrize('corruption', ['missing_pmst', 'nonzero_pmst', 'nonzero_mmst', 'wrong_slot'])
def test_pending_slots_do_not_hide_incomplete_or_conflicting_uploads(corruption):
    items, codes, slots, fixtures, _ = hybrid_source_fixture()
    block = slots['seasonSlotMappings']['2024-2025']
    target = {}
    for doc in delivery.round_default_documents(fixtures, codes, block['cavgSlotToCodeTeamCodeMapping'], {},
            rank_slots=block['rankSlotToCodeTeamCodeMapping']):
        target.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    if corruption == 'missing_pmst': target['pMST'].pop(0)
    elif corruption == 'nonzero_pmst': target['pMST'][0]['data']['DAP'] = 1
    elif corruption == 'nonzero_mmst': target['mMST'][0]['data']['H-DAP'] = 1
    else: target['mMST'][0]['data']['Match-No'] = 9
    with pytest.raises(BackendError):
        delivery.validate_pending_fixtures(fixtures, [], target, '20242025')


@pytest.mark.parametrize('first,second,gap,rate', [
    (77.5599, 76.4399, -1.12, -.015),
    (77.5099, 76.4099, -1.1, -.014),
])
def test_final_round_comparisons_keep_decimal_means_and_match_repeated_builds(first, second, gap, rate):
    base, codes, slots = aggregate_fixture()
    items = []
    for number, jmx in [(1, first), (2, second)]:
        for original in base:
            item = deepcopy(original)
            item['match_id'] += f'-r{number}'
            item['match']['round'] = number
            item['recording']['teamRating']['jmx'] = jmx
            items.append(item)
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    numbers = delivery.round_fixture_numbers(fixtures)
    generated = build_aggregates(items, codes, slots, fixture_numbers=numbers)
    original_rank = deepcopy(docs(generated, 'rank')[1])
    assert original_rank['R_Gap'] == gap
    assert original_rank['R_Rate'] == rate
    delivery.complete_scheduled_aggregates(generated, fixtures, codes, slots, {}, items,
                                         fixture_numbers=numbers)
    rank = docs(generated, 'rank')[1]
    assert rank['R_Gap'] == gap and rank['R_Rate'] == rate
    assert validate_aggregate_links(generated, items, codes, slots, fixture_numbers=numbers)['passed']
    published = {}
    for doc in generated['documents']:
        published.setdefault(doc['collection'], []).append(
            {'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    repeated = build_aggregates(items, codes, slots, fixture_numbers=numbers)
    delivery.complete_scheduled_aggregates(repeated, fixtures, codes, slots, published, items,
                                         fixture_numbers=numbers)
    assert docs(repeated, 'rank') == docs(generated, 'rank')
    for field in ('R_Gap', 'R_Rate'):
        old = rank[field]
        rank[field] += .01
        assert not validate_aggregate_links(generated, items, codes, slots, fixture_numbers=numbers)['passed']
        rank[field] = old


def test_legacy_excel_pairing_does_not_modify_source_documents_or_ambiguously_link_ids():
    items, codes, _, fixtures, target = hybrid_source_fixture()
    for col in ('dMST', 'pMST', 'mMST'):
        for row in target[col]:row['data'].pop('gm_id', None)
    original = deepcopy(target)
    _, context, numbers, info = delivery.merge_aggregate_sources(
        [fixtures[5]], items[10:12], target, codes, '20242025', 'auto')
    assert numbers[fixtures[5]['id']] == 6 and info['sqlMatches'] == 9
    assert len(context) == 10 and target == original
    assert sum(r['id'].startswith('sql-upload-') for r in context) == 9
    target['dMST'][10]['data']['gm_id'] = 'a-different-explicit-id'
    with pytest.raises(BackendError, match='contradicts'):
        delivery.merge_aggregate_sources([fixtures[5]], items[10:12], target, codes, '20242025', 'auto')


def test_hybrid_prior_round_edit_rolls_forward_through_round_eleven_and_matches_did_only():
    base, codes, slots, _, _ = hybrid_source_fixture()
    items = []
    for round_no in range(1, 12):
        for index, original in enumerate(base):
            i = deepcopy(original)
            i['match_id'] = f'20242025eplfixture{(round_no - 1) * 10 + index // 2 + 1:04d}'
            i['match']['round'] = round_no
            items.append(i)
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    numbers = delivery.round_fixture_numbers(fixtures)
    old = build_aggregates(items, codes, slots, fixture_numbers=numbers)
    target = {col: [] for col in delivery.AGGREGATES}
    for d in old['documents']:
        target[d['collection']].append({'id': d['document_id'], 'data': d['data']})
    target['dMST'] = []
    for i in items:
        row = {'gm_id': i['match_id'], 'PlSeason': '2024-2025', 'gm_round': i['match']['round'],
               't_code': i['recording']['teamId'], 'H-A': i['side'], 'gm_date': '2024.08.12',
               'Match': numbers[i['match_id']] * 2 - (i['side'] == 'H'),
               'IDX_CODE': resolve_team_code(codes, '2024-2025', i['recording']['teamId'])['IDX_CODE'],
               'JMX': i['recording']['teamRating']['jmx'], 'OG': 0,
               **{dest: i['recording']['kpi'][source] for dest, source in delivery.KPI_ALIASES.items()}}
        target['dMST'].append({'id': str(len(target['dMST'])), 'data': delivery.delivery_payload('dMST', row)})
    corrected = deepcopy(items[10:12])
    for i in corrected:
        i['recording']['teamRating']['jmx'] += 30
        i['match']['score'] = {'home': 2, 'away': 2}
        i['recording']['kpi'].update(GOAL=2, SSR=2 / 3)
    merged, _, numbers, info = delivery.merge_aggregate_sources(
        [fixtures[5]], corrected, target, codes, '20242025', 'auto')
    assert info['sqlMatches'] == 109 and len(merged) == 220
    generated = build_aggregates(merged, codes, slots, fixture_numbers=numbers)
    assert generated['complete'], generated['errors']
    assert delivery.validate_aggregate_links(generated, merged, codes, slots, fixture_numbers=numbers)['passed']
    last = next(r for r in docs(generated, 'rAVG') if r['Round'] == 11)
    assert last['M-AVG'] == 60.5 and last['S_AVG'] == 60.7
    rank = next(r for r in docs(generated, 'rank') if r['Round'] == 11)
    assert rank['WTT11'] == 31 and rank['WTT12'] == 1 and rank['WRK11'] == 10
    fully_did = deepcopy(items)
    fully_did[10:12] = corrected
    assert generated['documents'] == build_aggregates(fully_did, codes, slots, fixture_numbers=numbers)['documents']


def test_swagger_source_selection_is_a_minimal_post_form_with_status_first():
    app = FastAPI()
    app.include_router(api_aifootballx.router, prefix='/api/v1')
    schema = app.openapi()
    paths = list(schema['paths'])
    assert paths[0] == '/api/v1/aifootballx/send/status'
    assert list(schema['paths'][paths[0]]) == ['get']
    assert len(paths) == 10  # Status, cancellation, delivery and GOALX routes.
    for route in ('aggregates', 'all'):
        operation = schema['paths']['/api/v1/aifootballx/send/' + route]['post']
        assert not any(p['in'] == 'query' for p in operation.get('parameters', []))
        body = operation['requestBody']['content']['application/x-www-form-urlencoded']['schema']
        fields = schema['components']['schemas'][body['$ref'].split('/')[-1]]['properties']
        assert fields['source_mode']['default'] == 'auto'
        assert fields['source_mode']['enum'] == ['auto', 'did_only']
        assert 'hybrid' not in fields['source_mode']['description']
        assert 'GET' in fields['source_mode']['description'] and '전송 전' in fields['source_mode']['description']
    for route in ('matches', 'masters', 'default'):
        body = schema['paths']['/api/v1/aifootballx/send/' + route]['post']['requestBody']['content']['application/x-www-form-urlencoded']['schema']
        assert 'source_mode' not in schema['components']['schemas'][body['$ref'].split('/')[-1]]['properties']


@pytest.mark.parametrize('route', ['aggregates', 'all'])
@pytest.mark.parametrize('mode', ['auto', 'did_only', 'hybrid'])
def test_source_selection_post_form_reaches_scope_without_query_fields(monkeypatch, route, mode):
    # hybrid remains accepted for old callers, but is absent from Swagger.
    app = FastAPI()
    app.include_router(api_aifootballx.router, prefix='/api/v1')
    app.dependency_overrides[api_aifootballx.delivery_operator] = lambda: SimpleNamespace(uid='operator')
    submitted = []
    monkeypatch.setattr(api_aifootballx, 'delivery_service', lambda: SimpleNamespace(
        send_scope=lambda scope, owner: submitted.append((scope, owner)), public_status=lambda owner: {'status': 'queued'}))
    with TestClient(app) as client:
        response = client.post('/api/v1/aifootballx/send/' + route,
                               data={'season': '2026-2027', 'round_from': 11, 'round_to': 11, 'source_mode': mode})
        assert response.status_code == 202
        assert submitted[-1][0]['sourceMode'] == mode and submitted[-1][1] == 'operator'
        response = client.post('/api/v1/aifootballx/send/' + route,
                               data={'season': '2026-2027', 'source_mode': 'invalid'})
        assert response.status_code == 422 and len(submitted) == 1
        response = client.post('/api/v1/aifootballx/send/' + route + '?source_mode=hybrid',
                               data={'season': '2026-2027'})
        assert response.status_code == 202 and submitted[-1][0]['sourceMode'] == 'auto'


class AggregateTests(unittest.TestCase):
    def test_sql_reference_does_not_depend_on_old_firestore_values(self):
        items, codes, slots = aggregate_fixture()
        result = build_aggregates(items, codes, slots)
        report = validate_sql_facts(result, items, codes, slots)
        self.assertTrue(report['passed'], report['failures'])
        self.assertEqual(set(report['collections']), {'mMST', 'pMST', 'cAVG', 'rAVG', 'sAVG', 'rank'})
        self.assertEqual(report['ratings']['status'], 'skipped')
        # Missing current ratings cannot be counted as SQL value validation.
        for item in items:
            item['recording']['teamRating'] = None
        without = validate_sql_facts(build_aggregates(items, codes, slots), items, codes, slots)
        self.assertTrue(without['passed'])
        self.assertEqual(without['checked'], report['checked'])

    def test_sql_reference_detects_corruption_and_missing_document(self):
        items, codes, slots = aggregate_fixture()
        result = build_aggregates(items, codes, slots)
        docs(result, 'pMST')[0]['DAP'] += 1
        report = validate_sql_facts(result, items, codes, slots)
        self.assertFalse(report['passed'])
        self.assertTrue(any(f['field'] == 'DAP' for f in report['failures']))
        result['documents'] = [d for d in result['documents'] if d['collection'] != 'sAVG']
        report = validate_sql_facts(result, items, codes, slots)
        self.assertFalse(report['passed'])
        self.assertTrue(report['collections']['sAVG']['failed'])

    def test_current_mode_includes_excel_summary_fields(self):
        result = build_aggregates(*aggregate_fixture())
        rank = docs(result, 'rank')[0]
        self.assertEqual(result['calculation_mode'], 'current')
        for field in ('Season', 'S_Avg', 'R_Rate'):
            self.assertIn(field, rank)
        self.assertEqual(rank['WGR20'], rank['WRK20'] // 4 + 1)
        with self.assertRaisesRegex(ValueError, 'legacy-audit'):
            build_aggregates(*aggregate_fixture(), prediction_index_baselines=LEGACY_PREDICTION_BASELINES)

    def test_current_points_rank_uses_goal_difference_then_goals_then_idx(self):
        items, codes, slots = aggregate_fixture()
        # Both teams win with GD=2; T03 scores more and must rank above T01.
        for item in items[:2]:
            item['match']['score'] = {'home': 2, 'away': 0}
        for item in items[2:4]:
            item['match']['score'] = {'home': 3, 'away': 1}
        rank = docs(build_aggregates(items, codes, slots), 'rank')[0]
        self.assertEqual(rank['WRK3'], 1)  # T03
        self.assertEqual(rank['WRK1'], 2)  # T01
        self.assertEqual(len({rank[f'WRK{n}'] for n in range(1, 21)}), 20)

    def test_current_jmx_tie_uses_previous_played_round_growth(self):
        items, codes, slots = aggregate_fixture()
        second = deepcopy(items)
        for item in second:
            item['match_id'] += '-r2'
            item['match']['round'] = 2
            item['recording']['teamRating']['jmx'] = 70
        # T02 grows from 40 to 70, T01 from 60 to 70.
        items[0]['recording']['teamRating']['jmx'] = 60
        items[1]['recording']['teamRating']['jmx'] = 40
        ranks = docs(build_aggregates(items + second, codes, slots), 'rank')
        self.assertEqual(ranks[1]['RRK2'], 1)
        self.assertGreater(ranks[1]['RRK1'], ranks[1]['RRK2'])
        self.assertEqual(len({ranks[1][f'RRK{n}'] for n in range(1, 21)}), 20)

    def test_missing_previous_rating_blocks_current_jmx_rank(self):
        items, codes, slots = aggregate_fixture()
        second = deepcopy(items)
        items[0]['recording']['teamRating'] = None
        for item in second:
            item['match_id'] += '-r2'
            item['match']['round'] = 2
        rank = docs(build_aggregates(items + second, codes, slots), 'rank')[1]
        self.assertNotIn('RRK20', rank)

    def test_current_round_gap_does_not_skip_an_absent_round(self):
        items, codes, slots = aggregate_fixture()
        third = deepcopy(items)
        for item in third:
            item['match_id'] += '-r3'
            item['match']['round'] = 3
        rank = docs(build_aggregates(items + third, codes, slots), 'rank')[1]
        self.assertNotIn('R_Gap', rank)

    def test_all_six_collections(self):
        result = build_aggregates(*aggregate_fixture(), prediction_index_baselines=LEGACY_PREDICTION_BASELINES, calculation_mode='legacy-audit')
        self.assertEqual(result['summary']['collections'], {'pMST': 20, 'mMST': 10, 'cAVG': 1, 'rAVG': 1, 'rank': 1, 'sAVG': 1})
        self.assertFalse(result['write_enabled'])
        self.assertFalse(result['complete'])  # Forecast inputs/AVG definition remain absent.
        self.assertEqual(result['errors'], [])

    def test_rank_fields_use_team_code_independently_of_position(self):
        result = build_aggregates(*aggregate_fixture())
        self.assertEqual(docs(result, 'rank')[0]['RAV1'], 51)
        self.assertEqual(docs(result, 'cAVG')[0]['C1-AVG'], 51)
        self.assertEqual(docs(result, 'rank')[0]['WTT1'], 3)

    def test_competition_ties_and_grade(self):
        result = build_aggregates(*aggregate_fixture(), calculation_mode='legacy-audit')
        rank = docs(result, 'rank')[0]
        self.assertEqual(rank['WRK20'], 1)
        self.assertEqual(rank['WRK19'], 11)
        self.assertEqual(rank['WGR19'], 3)

    def test_cumulative_points_and_legacy_gap_rate_denominator(self):
        items, codes, slots = aggregate_fixture()
        second = deepcopy(items)
        for item in second:
            item['match_id'] += '-r2'
            item['match']['round'] = 2
            item['recording']['teamRating']['jmx'] += 10
        result = build_aggregates(items + second, codes, slots, calculation_mode='legacy-audit')
        ranks = docs(result, 'rank')
        self.assertEqual(ranks[1]['WTT20'], 6)
        self.assertEqual(ranks[1]['R_Gap'], 10)
        self.assertEqual(ranks[1]['R_Rate'], .142)  # 10/70.5, not 10/60.5.

    def test_no_legacy_score_fallback(self):
        items, codes, slots = aggregate_fixture()
        for item in items:
            item['recording']['teamRating'] = None
            item['source_evidence'] = {'legacy_gi_score': 99.9}
        result = build_aggregates(items, codes, slots)
        self.assertNotIn('H-FX', docs(result, 'mMST')[0])
        self.assertNotIn('gi_score', docs(result, 'pMST')[0])
        self.assertNotIn('C1-AVG', docs(result, 'cAVG')[0])
        self.assertNotIn('AI Rating', docs(result, 'sAVG')[0])

    def test_prediction_indices_are_opt_in_and_decimal_safe(self):
        items, codes, slots = aggregate_fixture()
        items[0]['recording']['kpi']['DAP'] = 201
        without = build_aggregates(items, codes, slots)
        self.assertNotIn('I-DAP', docs(without, 'pMST')[0])
        with_policy = build_aggregates(items, codes, slots, prediction_index_baselines=LEGACY_PREDICTION_BASELINES, calculation_mode='legacy-audit')
        self.assertEqual(docs(with_policy, 'pMST')[0]['I-DAP'], 50.3)
        self.assertEqual(rounded(Decimal('50.25')), 50.3)

    def test_same_season_avg_and_no_unused_forecasts(self):
        result = build_aggregates(*aggregate_fixture())
        self.assertNotIn('PH-DAP', docs(result, 'pMST')[0])
        self.assertEqual(docs(result, 'sAVG')[0]['AVG'], docs(result, 'sAVG')[0]['AI Rating'])
        self.assertEqual(docs(result, 'sAVG')[0]['AVG'], 60.5)
        self.assertNotIn('prediction', result['summary']['collections'])
        self.assertTrue(result['complete'], result['blocked'])

    def test_explicit_forecast_inputs(self):
        items, codes, slots = aggregate_fixture()
        forecast = {(items[0]['match_id'], 'H'): {'PH-DAP': 120}}
        result = build_aggregates(items, codes, slots, prediction_inputs=forecast, calculation_mode='legacy-audit')
        self.assertEqual(docs(result, 'pMST')[0]['PH-DAP'], 120)

    def test_unused_predictions_are_not_reported_as_missing(self):
        result = build_aggregates(*aggregate_fixture())
        self.assertFalse(any(b['collection'] == 'pMST' for b in result['blocked']))
        self.assertIn('prediction', result['excluded']['unused'])
        self.assertNotIn('rank.WGR*', result['excluded']['unused'])
        with self.assertRaisesRegex(ValueError, 'disabled'):
            build_aggregates(*aggregate_fixture(), prediction_inputs={})

    def test_invalid_own_goal_total_does_not_generate_negative_ssr(self):
        items, codes, slots = aggregate_fixture()
        items[1]['recording']['kpi'].update(GOAL=0, OG=1)
        result = build_aggregates(items, codes, slots, prediction_index_baselines=LEGACY_PREDICTION_BASELINES, calculation_mode='legacy-audit')
        row = next(d for d in docs(result, 'pMST') if d['t_code'] == 'T02')
        self.assertNotIn('I-SSR', row)

    def test_incomplete_round_does_not_claim_league_rank(self):
        items, codes, slots = aggregate_fixture()
        result = build_aggregates(items[:2], codes, slots)
        self.assertNotIn('WRK20', docs(result, 'rank')[0])
        self.assertNotIn('M-AVG', docs(result, 'rAVG')[0])
        self.assertTrue(result['blocked'])

    def test_missing_previous_round_does_not_claim_season_cumulative_values(self):
        items, codes, slots = aggregate_fixture()
        for item in items:
            item['match']['round'] = 2
        result = build_aggregates(items, codes, slots)
        self.assertNotIn('WTT20', docs(result, 'rank')[0])
        self.assertNotIn('WRK20', docs(result, 'rank')[0])
        self.assertNotIn('S_AVG', docs(result, 'rAVG')[0])

    def test_rescheduling_does_not_change_order_ids_or_mutate_input(self):
        items, codes, slots = aggregate_fixture()
        prior = deepcopy(items)
        before = build_aggregates(items, codes, slots)
        self.assertEqual(prior, items)
        for item in items:
            item['match']['date'] = '2025.05.31'
        after = build_aggregates(items, codes, slots)
        self.assertEqual([d['document_id'] for d in before['documents']], [d['document_id'] for d in after['documents']])

    def test_stale_rating_is_rejected(self):
        items, codes, slots = aggregate_fixture()
        items[0]['recording']['ratingBasedOn'] = 0
        result = build_aggregates(items, codes, slots)
        self.assertTrue(any('Stale rating' in e for e in result['errors']))

    def test_invalid_round_and_nonfinite_kpi_are_reported(self):
        items, codes, slots = aggregate_fixture()
        items[0]['match']['round'] = 0
        items[1]['recording']['kpi']['DAP'] = float('nan')
        result = build_aggregates(items, codes, slots)
        self.assertTrue(any('Round' in e for e in result['errors']))
        self.assertTrue(any('KPI' in e for e in result['errors']))

    def test_duplicate_side_and_missing_slots_are_reported(self):
        items, codes, slots = aggregate_fixture()
        result = build_aggregates(items + [items[0]], codes, {})
        self.assertTrue(result['errors'])
        self.assertTrue(any('slot' in str(b) for b in result['blocked']))

    def test_missing_fields_are_not_counted_as_equal(self):
        generated = {'documents': [{'collection': 'sAVG', 'data': {'SEASON': '24/25', 'TAP': 50}}],
                     'blocked': ['AVG missing'], 'errors': []}
        target = {'sAVG': [{'id': 'old', 'data': {'SEASON': '24/25', 'TAP': 50, 'AVG': 80}}]}
        result = compare(generated, target)
        self.assertEqual(result['collections']['sAVG']['omitted_field_counts'], {'AVG': 1})
        self.assertFalse(result['complete'])

    def test_binding_preserves_existing_random_id_and_uid(self):
        result = build_aggregates(*aggregate_fixture())
        target = {'sAVG': [{'id': 'legacy-random-id', 'data': {'SEASON': '24/25', 'uid': 'original-uid'}}]}
        bind_existing_documents(result, target)
        doc = next(d for d in result['documents'] if d['collection'] == 'sAVG')
        self.assertEqual(doc['document_id'], 'legacy-random-id')
        self.assertEqual(doc['data']['uid'], 'original-uid')
        self.assertEqual(doc['action'], 'replace-existing')

    def test_sql_is_parsed_as_data_and_rejects_wrong_season(self):
        sql = ("INSERT INTO `ff_game` (`gm_id`) VALUES ('wrong-season');\n"
               "INSERT INTO `ff_game_info` (`gm_id`, `gi_id`) VALUES ('wrong-season', 'id');\n")
        with patch.object(Path, 'open', return_value=StringIO(sql)):
            with self.assertRaisesRegex(ValueError, 'season'):
                read_sql(Path('input.sql'), '2024-2025')


# ==========================================================================
# delivery
# ==========================================================================


def document(ident='one'):
    return {'collection': 'Manager', 'document_id': ident, 'data': {'m_id': 12, 'uid': ident},
            'baseline': {'m_id': {'exists': False, 'value': None}, 'uid': {'exists': False, 'value': None}}, 'existed': False}


class Immediate:
    def submit(self, fn, *args):
        fn(*args)


class Source:
    stale = False
    passed = True

    def capture(self, scope, slot_path):
        return {'documents': [document('one'), document('two')], 'validation_passed': self.passed,
                'summary': {'documents': 2, 'matches': 1, 'failed_checks': 0}, 'errors': [], 'checks': []}, {'documents': {}, 'queries': []}

    def assert_fresh(self, guards):
        if self.stale:
            raise BackendError('changed', 409, 'aifootballx_source_changed')


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, 'get_settings', lambda: SimpleNamespace(aifootballx_write_enabled=True,
        aifootballx_slot_mapping_path=None, app_env='test'))
    source = Source()
    calls = []
    class Writer:
        fail_two = True
        def send(self, doc, preview):
            calls.append(doc['document_id'])
            if doc['document_id'] == 'two' and self.fail_two:
                raise RuntimeError('simulated network error containing a secret')
            return 'success'
    writer = Writer()
    svc = DeliveryService(JobStore(tmp_path), lambda: source, lambda: writer)
    svc.pool.shutdown()
    svc.pool = Immediate()
    return svc, source, writer, calls


def goalx_status_client(monkeypatch, svc):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import api_aifootballx
    monkeypatch.setattr(api_aifootballx, 'delivery_service', lambda: svc)
    app = FastAPI()
    app.include_router(api_aifootballx.router)
    app.dependency_overrides[api_aifootballx.delivery_operator] = lambda: SimpleNamespace(uid='operator')
    return TestClient(app)


@pytest.mark.parametrize('modes', [('goalx_rebuild', 'goalx'), ('goalx', 'goalx_rebuild')])
def test_goalx_status_only_returns_latest_goalx_request(service, monkeypatch, modes):
    svc, _, _, _ = service
    client = goalx_status_client(monkeypatch, svc)
    assert client.get('/aifootballx/goalx/status').json()['status'] == 'idle'
    jobs = []
    for index, mode in enumerate(modes):
        kind = 'goalx_rebuild' if mode == 'goalx_rebuild' else 'delivery'
        job, _ = svc.store.create(kind, {'seasonId': '20262027', 'mode': mode, 'roundFrom': index + 1}, 'operator')
        jobs.append(job)
        with svc.store.connect() as db:
            db.execute('UPDATE jobs SET created=? WHERE id=?', (index + 1, job))
        result = client.get('/aifootballx/goalx/status').json()
        assert result['jobId'] == job and result['mode'] == mode
        assert result['status'] == 'queued'
        assert 'rebuild' not in result and 'send' not in result
    # Older jobs finishing later must not replace the newest request.
    svc.store.set_job(jobs[0], 'complete', meta={'summary': {'oldResult': True}})
    # Other delivery groups, owners and internal jobs must not replace it either.
    svc.store.create('delivery', {'seasonId': '20262027', 'mode': 'matches'}, 'operator')
    svc.store.create('delivery', {'seasonId': '20262027', 'mode': 'goalx'}, 'another-operator')
    svc.store.create('preview', {'seasonId': '20262027', 'mode': 'goalx'}, 'operator', public=False)
    result = client.get('/aifootballx/goalx/status').json()
    assert result['jobId'] == jobs[-1] and result['status'] == 'queued'
    assert result['scope']['roundFrom'] == 2
    assert not result['summary']


@pytest.mark.parametrize('mode', ['goalx', 'goalx_rebuild'])
@pytest.mark.parametrize('state,expected', [('complete', 'complete'), ('failed', 'error'), ('running', 'running')])
def test_goalx_status_result_and_failure_reason_are_first(service, monkeypatch, mode, state, expected):
    svc, _, _, _ = service
    client = goalx_status_client(monkeypatch, svc)
    idle = client.get('/aifootballx/goalx/status').json()
    assert list(idle)[:3] == ['status', 'reason', 'failures']
    job, _ = svc.store.create('goalx_rebuild' if mode == 'goalx_rebuild' else 'delivery',
                              {'seasonId': '20262027', 'mode': mode}, 'operator')
    reason = '평점용 데이터가 부족합니다.' if state == 'failed' else None
    svc.store.set_job(job, state, meta={'failureReason': reason})
    result = client.get('/aifootballx/goalx/status').json()
    assert list(result)[:3] == ['status', 'reason', 'failures']
    assert result['status'] == expected and result['reason'] == reason
    assert result['operation'] == ('rebuild' if mode == 'goalx_rebuild' else 'send')


def test_persistent_idempotency_and_retry_only_failed_documents(service):
    svc, _, writer, calls = service
    preview = svc.preview({'seasonId': '20242025'}, 'operator')
    sent = svc.send(preview, 'operator', 'unique-key')
    assert svc.status(sent, 'operator')['state'] == 'partial'
    assert svc.status(sent, 'operator')['counts'] == {'failed': 1, 'success': 1}
    assert svc.send(preview, 'operator', 'unique-key') == sent
    assert calls == ['one', 'two']
    writer.fail_two = False
    svc.retry(sent, 'operator')
    assert calls == ['one', 'two', 'two']
    assert svc.status(sent, 'operator')['state'] == 'complete'
    assert svc.store.job(sent, 'operator')['state'] == JobStore(svc.store.root).job(sent, 'operator')['state']
    assert svc.status(sent, 'operator', state='success')['documents'][1]['attempts'] == 2
    assert 'secret' not in str(svc.status(sent, 'operator'))


def test_disabled_send_and_retry_never_construct_writer(service, monkeypatch):
    svc, _, _, calls = service
    preview = svc.preview({'seasonId': '20242025'}, 'operator')
    monkeypatch.setattr(delivery, 'get_settings', lambda: SimpleNamespace(aifootballx_write_enabled=False))
    with pytest.raises(BackendError, match='disabled'):
        svc.send(preview, 'operator', 'unique-key')
    with pytest.raises(BackendError, match='disabled'):
        svc.retry('missing', 'operator')
    assert calls == []


def test_invalid_preview_and_changed_source_cannot_send(service):
    svc, source, _, calls = service
    source.passed = False
    invalid = svc.preview({'seasonId': '20242025'}, 'operator')
    with pytest.raises(BackendError, match='validated'):
        svc.send(invalid, 'operator', 'invalid-key')
    source.passed = True
    valid = svc.preview({'seasonId': '20242025'}, 'operator')
    source.stale = True
    sent = svc.send(valid, 'operator', 'valid-key')
    assert svc.status(sent, 'operator')['state'] == 'failed'
    assert svc.status(sent, 'operator')['error'] == 'aifootballx_source_changed'
    assert calls == []


def test_destination_preflight_checks_later_pages_before_any_write(service):
    svc, source, writer, calls = service
    original = source.capture
    def capture(scope, slots):
        report, guards = original(scope, slots)
        report['documents'] = [document(str(n)) for n in range(101)]
        report['summary']['documents'] = 101
        return report, guards
    source.capture = capture
    checked = []
    def preflight(rows):
        checked.append(len(rows))
        if len(checked) == 2:
            raise BackendError('late page identity collision', 409, 'aifootballx_destination_changed')
    writer.preflight = preflight
    preview = svc.preview({'seasonId': '20242025'}, 'operator')
    sent = svc.send(preview, 'operator', 'preflight-all-pages')
    assert checked == [100, 1] and calls == []
    assert svc.status(sent, 'operator')['error'] == 'aifootballx_destination_changed'


def test_all_late_capture_failure_is_not_reported_as_validated_or_written(service):
    svc, source, _, calls = service
    original = source.capture
    source.split_scopes = lambda scope: [{**scope, 'mode': 'masters'}, {**scope, 'mode': 'aggregates'}]
    def capture(scope, slots):
        if scope['mode'] == 'aggregates':
            raise BackendError('SQL fixture identity conflict', 409, 'aifootballx_fixture_conflict')
        return original(scope, slots)
    source.capture = capture
    svc.send_scope({'seasonId': '20242025', 'mode': 'all', 'unified': True, 'sourceMode': 'auto'}, 'operator')
    result = svc.public_status('operator')
    assert result['status'] == 'error' and result['validationPassed'] is False
    assert calls == []


def test_sql_source_guards_reject_changes_and_only_accept_own_exact_outputs():
    source = object.__new__(delivery.SourceCapture)
    state = {'version': 'v1', 'data': {'DAP': 40}, 'present': True}
    path = 'dMST/sql-team'
    def snapshot():
        return SimpleNamespace(id='sql-team', reference=SimpleNamespace(path=path), exists=state['present'],
                               update_time=SimpleNamespace(isoformat=lambda: state['version']),
                               to_dict=lambda: state['data'])
    class Query:
        def select(self, fields): return self
        def limit(self, bound): return self
        def stream(self, **opts): return [snapshot()] if state['present'] else []
    source.target = SimpleNamespace(collection=lambda _: Query(),
                                    document=lambda _: SimpleNamespace(get=lambda **opts: snapshot()))
    source.did = SimpleNamespace(get_all=lambda *args, **opts: [])
    guards = {'documents': {}, 'queries': [{'database': 'target', 'path': 'dMST', 'filters': [],
                                           'bound': 10, 'versions': {'sql-team': 'v1'}}]}
    source.assert_fresh(guards)
    state['version'] = 'v2'; state['data'] = {'DAP': 41}
    with pytest.raises(BackendError, match='SQL/destination source changed'):
        source.assert_fresh(guards)
    guards['target_outputs'] = {path: delivery.fingerprint({'DAP': 41})}
    source.assert_fresh(guards)  # Exact manifest output, e.g. a retry after own write.
    state['data'] = {'DAP': 42}
    with pytest.raises(BackendError): source.assert_fresh(guards)
    state['present'] = False
    with pytest.raises(BackendError): source.assert_fresh(guards)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('existed', [False, True])
def test_saved_output_guard_accepts_writer_preserved_numeric_types(tmp_path, monkeypatch, batch, existed):
    from firebase_admin import firestore
    monkeypatch.setattr(firestore, 'transactional', lambda fn: fn)
    path = 'TACTIC/legacy'
    old = {'uid': 'legacy', 'gm_id': 'match', 'gr_pos_x': 787, 'gr_pos_y': 40,
           'manual': {'number': 1, 'series': [2, 0.0]},
           'createdAt': datetime(2025, 1, 1, tzinfo=timezone.utc)}
    planned = {**delivery.encode(old), 'gr_pos_x': 787.0, 'gr_pos_y': 40.0,
               'manual': {'number': 1.0, 'series': [2.0, 0]},
               'DID_RECORD_PATH': 'matches/match/recordings/H/records/raw'}
    state = {path: deepcopy(old)} if existed else {}
    versions = {path: 'v1'} if existed else {}

    class Ref:
        def __init__(self, path): self.path = path
        def document(self, ident): return Ref(self.path + '/' + ident)
        def get(self, **kwargs):
            return SimpleNamespace(id=self.path.rsplit('/', 1)[-1], reference=self,
                exists=self.path in state, to_dict=lambda: deepcopy(state.get(self.path)),
                update_time=SimpleNamespace(isoformat=lambda: versions.get(self.path)))
        def select(self, fields): return self
        def limit(self, limit): return self
        def stream(self, **kwargs):
            return iter(Ref(p).get() for p in state if p.rpartition('/')[0] == self.path)

    class Transaction:
        def set(self, ref, data, merge=False):
            assert merge is False
            state[ref.path] = deepcopy(data)
            versions[ref.path] = 'v2'

    client = SimpleNamespace(project='aifootballx', collection=lambda name: Ref(name),
        document=lambda p: Ref(p), transaction=Transaction,
        get_all=lambda refs, **kwargs: [ref.get() for ref in refs])
    source = delivery.SourceCapture(SimpleNamespace(project='jpd-did'), client)
    guards = {'documents': {}, 'queries': [{'database': 'target', 'path': 'TACTIC',
        'filters': [], 'bound': 10, 'versions': {'legacy': 'v1'} if existed else {}}]}
    doc = {'collection': 'TACTIC', 'document_id': 'legacy', 'data': planned,
           'existed': existed, 'baseline': delivery.replacement_baseline(planned, delivery.encode(old) if existed else None)}
    store = delivery.JobStore(tmp_path)
    preview_id, _ = store.create('preview', {'mode': 'matches', 'seasonId': '20252026'}, 'operator')
    store.save_preview(preview_id, {'documents': [doc], 'validation_passed': True,
        'errors': [], 'checks': [], 'summary': {'matches': 1, 'documents': 1}}, guards)
    store.finalize_preview(preview_id, 'operator', source)
    saved = store.job(preview_id, 'operator')['meta']['guards']

    writer = delivery.FirestoreWriter(client)
    if batch:
        assert writer.send_many([doc], preview_id) == ['success']
    else:
        assert writer.send(doc, preview_id) == 'success'
    assert delivery.encode(state[path]) == planned
    if existed:
        assert type(state[path]['gr_pos_x']) is int
        assert type(state[path]['manual']['series'][0]) is int
        assert state[path]['createdAt'] is not None and isinstance(state[path]['createdAt'], datetime)
        assert delivery.fingerprint(delivery.encode(state[path])) != delivery.fingerprint(planned)
    source.assert_fresh(saved)

    for field, value in [('gr_pos_x', 788), ('uid', 'different'), ('manual', {'unexpected': True})]:
        committed = deepcopy(state[path])
        state[path][field] = value
        with pytest.raises(BackendError, match='SQL/destination source changed'):
            source.assert_fresh(saved)
        state[path] = committed
    if existed:
        del state[path]
        with pytest.raises(BackendError, match='SQL/destination source changed'):
            source.assert_fresh(saved)


def test_firestore_writer_preflight_checks_real_baseline_without_writing():
    row = document('one')
    state = {'exists': True, 'data': {'m_id': 999, 'uid': 'one'}}
    ref = SimpleNamespace(path='Manager/one')
    client = SimpleNamespace(project='aifootballx',
        collection=lambda _: SimpleNamespace(document=lambda _: ref),
        get_all=lambda refs, **kwargs: [SimpleNamespace(reference=ref, exists=state['exists'],
                                                       to_dict=lambda: state['data'])])
    writer = FirestoreWriter(client)
    with pytest.raises(BackendError, match='existence changed'):
        writer.preflight([row])
    state['exists'] = False
    writer.preflight([row])
    state['exists'] = True; state['data'] = row['data']
    writer.preflight([row])  # An already delivered exact payload is idempotent.


def test_keys_and_jobs_are_owner_scoped(service):
    svc, _, _, _ = service
    first = svc.preview({'seasonId': '20242025'}, 'operator')
    second = svc.preview({'seasonId': '20252026'}, 'operator')
    svc.send(first, 'operator', 'unique-key')
    with pytest.raises(BackendError, match='another preview'):
        svc.send(second, 'operator', 'unique-key')
    with pytest.raises(BackendError) as error:
        svc.status(first, 'other')
    assert error.value.status_code == 404


def test_full_replacement_rejects_concurrent_changes_including_legacy_fields():
    doc = document()
    doc['existed'] = True
    doc['baseline'] = {'m_id': {'exists': True, 'value': 10}, 'uid': {'exists': True, 'value': 'one'}}
    current = {'m_id': 10, 'uid': 'one', 'Coach': 'manual text', 'Captain': 15}
    doc['baseline'] = delivery.replacement_baseline(doc['data'], current)
    assert decide_merge(doc, current)
    assert current['Coach'] == 'manual text'
    assert not decide_merge(doc, doc['data'])
    with pytest.raises(BackendError, match='document changed'):
        decide_merge(doc, {**current, 'm_id': 13})
    bad = deepcopy(doc)
    bad['data']['Coach'] = 'overwrite'
    with pytest.raises(BackendError, match='Unowned'):
        validate_document(bad)


def test_atomic_receipt_prevents_duplicate_merge_after_lost_ack(monkeypatch):
    from firebase_admin import firestore
    monkeypatch.setattr(firestore, 'transactional', lambda fn: fn)
    data, writes = {}, []
    class Ref:
        def __init__(self, path): self.path = path
        def document(self, ident): return Ref(self.path + '/' + ident)
        def get(self, transaction):
            return SimpleNamespace(exists=self.path in data, to_dict=lambda: data.get(self.path))
    class Transaction:
        def set(self, ref, value, merge=False):
            writes.append(ref.path)
            data[ref.path] = {**data.get(ref.path, {}), **value} if merge else value
    client = SimpleNamespace(project='aifootballx', collection=lambda name: Ref(name), transaction=Transaction)
    writer = FirestoreWriter(client)
    assert writer.send(document(), 'preview1') == 'success'
    assert writer.send(document(), 'preview1') == 'skipped'
    assert writes.count('Manager/one') == 1
    assert len(writes) == 2  # payload + receipt, both inside the transaction
    changed = document()
    changed['data']['m_id'] = 13
    changed['existed'] = True
    changed['baseline'] = {'m_id': {'exists': True, 'value': 12}, 'uid': {'exists': True, 'value': 'one'}}
    assert writer.send(changed, 'preview2') == 'success'
    restored = document()
    restored['existed'] = True
    restored['baseline'] = {'m_id': {'exists': True, 'value': 13}, 'uid': {'exists': True, 'value': 'one'}}
    # The same payload in a later source snapshot may be a legitimate correction.
    assert writer.send(restored, 'preview3') == 'success'
    assert data['Manager/one']['m_id'] == 12


def test_new_season_setup_is_deterministic_and_reuses_saved_codes():
    items, codes, _ = aggregate_fixture()
    matches = {i['match_id']: {'id': i['match_id'], 'data': i['match']} for i in items}
    for row in codes: row['data']['PlSeason'] = None
    plan = plan_new_season('2024-2025', list(matches.values()), codes, {}, {'seasonSlotMappings': {}})
    assert plan['new_season']
    assert len(plan['documents']) == 20
    assert plan == plan_new_season('2024-2025', list(reversed(matches.values())), codes, {}, {'seasonSlotMappings': {}})
    old = plan_new_season('2024-2025', list(matches.values()), codes, {'rank': [{'id': 'old'}]}, {'seasonSlotMappings': {}})
    assert old == plan
    # The new season's slot choices survive a backend restart/new preview.
    saved = plan_new_season('2024-2025', list(matches.values()), codes + plan['code_rows'],
                            {'rank': [{'id': 'created'}]}, {'seasonSlotMappings': {}})
    assert saved['slots'] == plan['slots']
    assert not saved['documents'] and not saved['new_season']


def test_season_setup_repairs_only_missing_codes_and_blocks_conflicts():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    for row in codes:
        row['data']['PlSeason'] = None
    original = plan_new_season('2024-2025', fixtures, codes, {}, slots)
    saved = original['code_rows'][:19]
    before = deepcopy(saved)
    repaired = plan_new_season('2024-2025', fixtures, codes + saved,
                               {'rank': [{'id': 'round1'}]}, original['slots'])
    assert repaired['code_rows'] == original['code_rows'][19:]
    assert len(repaired['documents']) == 1 and saved == before
    conflicting = deepcopy(saved)
    conflicting[0]['data']['POSITION'] = original['code_rows'][19]['data']['POSITION']
    fixed = plan_new_season('2024-2025', fixtures, codes + conflicting, {}, original['slots'])
    assert any(d['data']['POSITION'] == original['code_rows'][0]['data']['POSITION'] for d in fixed['documents'])
    conflicting = deepcopy(saved)
    conflicting[0]['data']['DID_CAVG_SLOT'] = 99
    fixed = plan_new_season('2024-2025', fixtures, codes + conflicting, {}, original['slots'])
    assert all('DID_CAVG_SLOT' not in d['data'] for d in fixed['documents'])
    with pytest.raises(BackendError, match='Ambiguous common team code'):
        plan_new_season('2024-2025', fixtures, codes + saved + saved[:1], {}, original['slots'])
    collision = {'id': original['code_rows'][19]['id'], 'data': {'PlSeason': 'other-season'}}
    with pytest.raises(BackendError, match='destination already exists'):
        plan_new_season('2024-2025', fixtures, codes + saved + [collision], {}, original['slots'])


def test_aggregate_round_two_reuses_persisted_codes_and_repairs_legacy_missing_codes():
    items, codes, slots = aggregate_fixture()
    for row in codes:
        row['data']['PlSeason'] = None
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    setup = plan_new_season('2024-2025', fixtures, codes, {}, slots)
    evidence = {'did_matches': fixtures, 'ai_samples': {'code': codes + setup['code_rows']},
                'target_existing': {}}
    first = delivery.generate_masters(evidence, fixtures, items, setup['slots'], setup,
                                      'aggregates', selected_fixtures=fixtures)
    assert first['validation_passed'], first['errors']
    assert len(docs(first, 'code')) == 20
    stale = deepcopy(items)
    stale[0]['recording']['ratingBasedOn'] = 0
    blocked = delivery.generate_masters(evidence, fixtures, stale, setup['slots'], setup,
                                        'aggregates', selected_fixtures=fixtures)
    assert not blocked['validation_passed'] and not blocked['documents']
    target = {}
    for doc in first['documents']:
        target.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': doc['data']})
    later = deepcopy(items)
    for item in later:
        item['match_id'] += '-r2'
        item['match']['round'] = 2
        item['match']['date'] = '2024.08.19'
    later_fixtures = [{'id': i['match_id'], 'data': i['match']} for i in later if i['side'] == 'H']
    all_fixtures = fixtures + later_fixtures
    for persisted in (True, False):
        available_codes = codes + (target['code'] if persisted else [])
        next_setup = plan_new_season('2024-2025', all_fixtures, available_codes, target, setup['slots'])
        evidence = {'did_matches': all_fixtures,
                    'ai_samples': {'code': available_codes + next_setup['code_rows']},
                    'target_existing': {col: rows for col, rows in target.items() if persisted or col != 'code'}}
        second = delivery.generate_masters(evidence, all_fixtures, items + later, next_setup['slots'],
                                           next_setup, 'aggregates', selected_fixtures=later_fixtures)
        assert second['validation_passed'], second['errors']
        assert len(docs(second, 'code')) == (0 if persisted else 20)
        assert {row['gm_round'] for row in docs(second, 'pMST')} == {2}
        assert {row['Round'] for row in docs(second, 'rank')} == {2}


def test_season_player_master_uses_latest_season_contract_for_every_scope():
    items, codes, _ = aggregate_fixture()
    all_matches = [{'id': 'first', 'data': {**items[0]['match'], 'date': '2024.08.12'}},
                   {'id': 'last', 'data': {**items[0]['match'], 'date': '2025.05.20'}}]
    evidence = {'ai_samples': {'code': codes}, 'player_contracts': {'0001': [
        {'teamId':'T01','leagueId':'EPL','from':'2024-07-01','to':'2024-12-31','no':'1','pos':'MF'},
        {'teamId':'T02','leagueId':'EPL','from':'2025-01-01','to':None,'no':'2','pos':'FW'}]}}
    result = season_player({'p_id':1,'t_code':'T01','p_name':'name'}, 'Player', evidence, all_matches)
    assert result['t_code'] == 'T02'
    assert result['pt_num'] == 2
    evidence['player_contracts']['0001'].append({'teamId':'T01','leagueId':'EPL','from':'2025-01-01','to':None,'no':'3','pos':'FW'})
    with pytest.raises(BackendError, match='Ambiguous'):
        season_player({'p_id':1},'Player',evidence,all_matches)


def test_batch_writer_keeps_receipts_atomic_and_preflights_conflicts(monkeypatch):
    from firebase_admin import firestore
    monkeypatch.setattr(firestore, 'transactional', lambda fn: fn)
    data, writes = {}, []
    class Ref:
        def __init__(self, path): self.path = path
        def document(self, ident): return Ref(self.path + '/' + ident)
    class Transaction:
        def set(self, ref, value, merge=False):
            writes.append(ref.path)
            data[ref.path] = {**data.get(ref.path,{}),**value} if merge else value
    def get_all(refs, **kwargs):
        return [SimpleNamespace(reference=ref,exists=ref.path in data,to_dict=lambda p=ref.path:data.get(p)) for ref in refs]
    client = SimpleNamespace(project='aifootballx',collection=lambda n:Ref(n),transaction=Transaction,get_all=get_all)
    writer = FirestoreWriter(client)
    assert writer.send_many([document('one'),document('two')],'preview') == ['success','success']
    assert writer.send_many([document('one'),document('two')],'preview') == ['skipped','skipped']
    assert len(writes) == 4
    data['Manager/conflict']={'m_id':999}
    with pytest.raises(BackendError):
        writer.send_many([document('fresh'),document('conflict')],'next')
    assert 'Manager/fresh' not in data


def test_query_membership_guard_catches_new_source_children():
    from backend.system.system_aifootballx import SourceCapture
    source = SourceCapture(SimpleNamespace(project='jpd-did'), SimpleNamespace(project='aifootballx'))
    snapshot = SimpleNamespace(id='new', exists=True, update_time=SimpleNamespace(isoformat=lambda:'v2'))
    source.query = lambda *args: SimpleNamespace(limit=lambda _:SimpleNamespace(stream=lambda **kw:[snapshot]))
    with pytest.raises(BackendError, match='source collection changed'):
        source.assert_fresh({'documents':{},'queries':[{'path':'records','filters':[],'bound':20,'versions':{}}]})


def test_whole_season_preview_streams_chunks_and_deduplicates_shared_documents(service):
    svc, source, _, _ = service
    source.split_scopes = lambda scope: [scope, scope]
    ident = svc.preview({'seasonId':'20242025'},'operator')
    result = svc.status(ident,'operator')
    assert result['state'] == 'validated'
    assert result['summary']['matches'] == 2
    assert result['summary']['documents'] == 2
    assert len(result['documents']) == 2


def test_preview_chunk_merge_rejects_source_version_change():
    from backend.system.system_aifootballx import merge_guards
    first={'documents':{'players/one':'v1'},'queries':[]}
    assert merge_guards(first,first) == first
    with pytest.raises(BackendError, match='source changed'):
        merge_guards(first,{'documents':{'players/one':'v2'},'queries':[]})


def test_preview_chunks_accept_unchanged_queries_after_json_storage(service):
    svc, source, _, _ = service
    source.split_scopes = lambda scope: [scope, scope]
    original_capture = source.capture
    def capture(scope, slot_path):
        report, guards = original_capture(scope, slot_path)
        guards['queries'] = [{'path': 'matches', 'filters': [('seasonId', '==', '20232024')],
                              'bound': 2000, 'versions': {'match-one': 'v1'}}]
        return report, guards
    source.capture = capture
    ident = svc.preview({'seasonId': '20232024'}, 'operator')
    assert svc.status(ident, 'operator')['state'] == 'validated'


@pytest.mark.parametrize('change', ['update', 'add', 'remove'])
def test_preview_chunk_merge_still_rejects_query_changes_after_json_storage(change):
    query = {'path': 'matches', 'filters': [('seasonId', '==', '20232024')],
             'bound': 2000, 'versions': {'match-one': 'v1'}}
    previous = json.loads(json.dumps({'documents': {}, 'queries': [query]}))
    if change == 'update':
        query['versions']['match-one'] = 'v2'
    elif change == 'add':
        query['versions']['match-two'] = 'v1'
    else:
        query['versions'].clear()
    with pytest.raises(BackendError, match='source collection changed'):
        delivery.merge_guards(previous, {'documents': {}, 'queries': [query]})


def test_send_by_inputs_runs_async_validation_and_retries_only_failures(service):
    svc, source, writer, calls=service
    scope={'seasonId':'20242025','roundFrom':1,'roundTo':1,'matchId':None}
    svc.send_scope(scope,'operator')
    status=svc.public_status('operator')
    assert status['status']=='fail' and status['reason']
    assert status['failures'][0]['documentId']=='two'
    assert status['jobId'] and 'previewId' not in status
    writer.fail_two=False
    svc.send_scope(scope,'operator')
    assert svc.public_status('operator')['status']=='complete'
    assert calls==['one','two','two']


def test_invalid_scope_send_reports_validation_reasons_without_writes(service):
    svc,source,_,calls=service
    source.passed=False
    svc.send_scope({'seasonId':'20242025'},'operator')
    status=svc.public_status('operator')
    assert status['status']=='fail'
    assert status['reason']
    assert calls==[]


def test_old_validation_policy_cannot_publish_cached_preview(service):
    svc,_,_,calls=service
    ident=svc.preview({'seasonId':'20242025'},'operator')
    job=svc.store.job(ident,'operator'); job['meta']['validationPolicy']='old-partial-policy'
    svc.store.set_job(ident,'validated',meta=job['meta'])
    sent=svc.send(ident,'operator','old-preview-key')
    assert svc.status(sent,'operator')['error']=='aifootballx_preview_outdated'
    assert not calls


def test_swagger_routes_validate_scope_and_require_operator(service, monkeypatch):
    svc, _, writer, _ = service
    writer.fail_two = False
    monkeypatch.setattr(api_aifootballx, 'delivery_service', lambda: svc)
    app = FastAPI()
    app.include_router(api_aifootballx.router, prefix='/api/v1')
    @app.exception_handler(BackendError)
    async def error(_, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({'error': exc.code}, status_code=exc.status_code)
    app.dependency_overrides[api_aifootballx.delivery_operator] = lambda: CurrentUser(uid='operator', claims={})
    client = TestClient(app)
    assert client.post('/api/v1/aifootballx/send/matches', data={'season':'2024-2025','round_from':5,'round_to':1}).status_code == 422
    assert client.post('/api/v1/aifootballx/send/matches', data={'season':'2024-2025','gm_id':'20252026x'}).status_code == 422
    result = client.post('/api/v1/aifootballx/send/matches', data={'season':'2024-2025','round_from':1,'round_to':1})
    assert result.status_code == 202
    assert result.json()['jobId']
    assert result.json()['scope']['seasonId'] == '20242025'
    response=client.get('/api/v1/aifootballx/send/status').json()
    assert response['validationPassed'] and response['status']=='complete'
    paths=app.openapi()['paths']
    assert list(paths)==['/api/v1/aifootballx/send/status', '/api/v1/aifootballx/send/cancel', '/api/v1/aifootballx/send/default', '/api/v1/aifootballx/send/matches',
                             '/api/v1/aifootballx/goalx/status', '/api/v1/aifootballx/goalx/rebuild', '/api/v1/aifootballx/send/goalx', '/api/v1/aifootballx/send/masters', '/api/v1/aifootballx/send/aggregates', '/api/v1/aifootballx/send/all']
    assert not paths['/api/v1/aifootballx/send/status']['get'].get('parameters')
    for path in ('default','matches','masters','aggregates','all'):
        endpoint=paths['/api/v1/aifootballx/send/'+path]['post']
        assert 'application/x-www-form-urlencoded' in endpoint['requestBody']['content']
        assert not endpoint.get('parameters')
    with pytest.raises(BackendError) as rejected:
        api_aifootballx.delivery_operator(CurrentUser(uid='u', claims={'auth': 'local_frontend'}))
    assert rejected.value.status_code == 403


# ==========================================================================
# full_validation
# ==========================================================================


def rating_fixture():
    body={'gm_id':'m','side':'H','teamId':'T1','opponentTeamId':'T2','kpiVersion':1,
          'teamKpi':{'DAP':154,'DTP':7,'SHOT':10,'GOAL':1,'OG':0},'playerKpis':[]}
    result={k:body[k] for k in ('gm_id','side','teamId','opponentTeamId','kpiVersion')}
    result.update(ratingBasedOn=1,playerRatings=[],teamRating={'jmx':70.2867,'jmxSeries':[70.2867]*20,
                   'apx':38.5,'apxGrade':'F','tpx':58.3333,'tpxGrade':'D','fpx':50.0,'fpxGrade':'D'})
    return body,result


def test_current_rating_checks_identity_version_baselines_and_terminal_value():
    body,response=rating_fixture()
    assert all(c['passed'] for c in validate_rating(body,response))
    response['gm_id']='other'
    assert any(c['name']=='response-link-gm_id' and not c['passed'] for c in validate_rating(body,response))


def test_current_rating_rejects_visible_50_point_f_grade():
    body,response=rating_fixture()
    response['teamRating']['fpxGrade']='F'
    failed=[c['name'] for c in validate_rating(body,response) if not c['passed']]
    assert failed==['team-fpx-grade']


def test_current_rating_fpx_includes_own_goals_without_changing_shots():
    body,response=rating_fixture()
    body['teamKpi']['OG']=1
    failed=[c for c in validate_rating(body,response) if not c['passed']]
    assert not failed
    response['teamRating']['fpx']=33.3333
    assert any(c['name']=='team-fpx-NEW-baseline' for c in validate_rating(body,response) if not c['passed'])


def test_current_rating_cannot_omit_player_identities():
    body,response=rating_fixture()
    body['playerKpis']=[{'playerId':'0000000001'}]
    assert any(c['name']=='all-player-identities' and not c['passed'] for c in validate_rating(body,response))


# ==========================================================================
# preview
# ==========================================================================


def preview_fixture():
    match_id = '20232024fixture0001'
    match = {'seasonId': '20232024', 'leagueId': 'EPL', 'round': 1, 'date': '2023.08.12',
             'homeTeamId': 'E-H', 'awayTeamId': 'E-A', 'score': {'home': 1, 'away': 1}}
    evidence = {'source_recordings': [], 'did_matches': [{'id': match_id, 'data': match}],
                'ai_samples': {'code': []}, 'target_existing': {}, 'projects': {},
                'player_profiles': {}, 'player_contracts': {}}
    for side, team, no in [('H', 'E-H', 100), ('A', 'E-A', 200)]:
        rows = [{'id': 'pass', 'data': {'half': 'H1', 'halfSeconds': 299, 'seq': 1,
                                      'act': 'P', 'res': 'O', 'area': 8, 'posX': 100, 'posY': 0}},
                {'id': 'shot', 'data': {'half': 'H1', 'halfSeconds': 300, 'seq': 2,
                                      'act': 'S', 'res': 'GOAL', 'area': 2, 'posX': 0, 'posY': 100}}]
        item = {'match_id': match_id, 'match': deepcopy(match), 'side': side,
                'recording': {'teamId': team, 'status': 'final', 'kpiVersion': 1, 'ratingBasedOn': 1,
                              'halves': {'H1': {'seconds': 2900}}, 'lineup': {}},
                'children': {'records': rows, 'playerStats': []}}
        kpi = calculate_kpis(source_records(item)).team_kpi
        fpx = (min(kpi['SHOT'] / 15 * 100, 99.9) + min(kpi['GOAL'] / 3 * 100, 99.9)) / 2
        item['recording'].update(kpi=kpi, teamRating={'apx': kpi['DAP'] / 4, 'tpx': kpi['DTP'] / 12 * 100,
                                                     'fpx': fpx, 'jmx': 50, 'jmxSeries': [50] * 20, 'jmxSeries1min': [50] * 92})
        evidence['source_recordings'].append(item)
        evidence['ai_samples']['code'].append({'data': {'TCODE': team, 'PlSeason': None,
                                                       'IDX_NAME': side + 'X', 'Team Code': no // 100, 'No': no}})
    return evidence, match_id


def build(evidence, match_id):
    return build_preview(evidence, match_id, covers=JpdDidData._contract_covers_match_date)


class PreviewTests(unittest.TestCase):
    def test_half_open_intervals_and_stoppage(self):
        self.assertEqual([bucket('H1', t) for t in (0, 299, 300, 2699, 2700, 3600)], [0, 0, 1, 8, 9, 9])
        self.assertEqual(bucket('H2', 300), 11)
        with self.assertRaises(ValueError):
            bucket('H3', 0)

    def test_pitch_conversion_reverses_import(self):
        self.assertEqual(pitch_coordinate(100, 971), 971)
        self.assertEqual(pitch_coordinate(50, 634), 317)
        self.assertEqual(pitch_coordinate(928 / 971 * 100, 971), 928)
        self.assertEqual(pitch_coordinate(-4 / 971 * 100, 971), -4)
        with self.assertRaises(ValueError):
            pitch_coordinate(float('nan'), 971)

    def test_grade_thresholds(self):
        self.assertEqual([grade(n) for n in (0, 40, 49.9, 50, 60, 70, 80, 90, 99.9)],
                         ['F', 'F', 'F', 'D', 'C', 'B', 'A', 'A+', 'A+'])

    def test_destination_dates(self):
        self.assertEqual(dotted_date('2023-08-12'), '2023.08.12')
        self.assertEqual(dotted_date('0000.00.00'), '0000.00.00')
        with self.assertRaises(ValueError):
            dotted_date('unknown')

    def test_dtp_count_once_at_path_end_and_cumulative_ssr(self):
        evidence, _ = preview_fixture()
        records = source_records(evidence['source_recordings'][0])
        values = intervals(records, calculate_kpis(records))
        self.assertEqual(sum(values['DTP']), 1)
        self.assertEqual(values['DTP'][0:2], [0, 1])
        self.assertEqual(values['SSR'][0:3], [0, 1, 1])
        self.assertEqual(values['SSR'][10], 1)

        item = evidence['source_recordings'][0]
        item['children']['records'].append({'id': 'second-half-shot', 'data': {
            'half': 'H2', 'halfSeconds': 300, 'seq': 3, 'act': 'S', 'res': 'O', 'area': 2}})
        records = source_records(item)
        values = intervals(records, calculate_kpis(records))
        self.assertEqual(values['SSR'][10], 1)
        self.assertEqual(values['SSR'][11:], [.5] * 9)

    def test_team_goal_intervals_include_own_goals(self):
        evidence, _ = preview_fixture()
        item = evidence['source_recordings'][0]
        for row in item['children']['records']:
            row['data'].update(legacyPathId='one', legacyPathType='DTP', legacyPathTtp=True,
                               legacyKpiFlags={'goal': row['id'] == 'shot', 'shot': row['id'] == 'shot'})
        item['children']['records'][1]['data']['playerId'] = 'OWN'
        records = source_records(item)
        values = intervals(records, calculate_kpis(records))
        self.assertEqual(sum(values['GOAL']), 1)

    def test_complete_preview_and_exclusions(self):
        evidence, match_id = preview_fixture()
        report = build(evidence, match_id)
        self.assertTrue(report['validation_passed'], report['errors'])
        self.assertFalse(report['write_enabled'])
        self.assertEqual(report['summary']['collections']['TACTIC'], 4)
        dmst = [d['data'] for d in report['documents'] if d['collection'] == 'dMST']
        self.assertEqual([d['Match'] for d in dmst], [2, 1])
        self.assertTrue(all('BAP(AiBuildup)' not in d and not any(k.startswith('X-') for k in d) for d in dmst))

    def test_repeat_and_date_change_preserve_candidate_ids(self):
        evidence, match_id = preview_fixture()
        before = build(evidence, match_id)
        for item in evidence['source_recordings']:
            item['match']['date'] = '2023.12.31'
        after = build(evidence, match_id)
        self.assertEqual([(d['collection'], d['document_id']) for d in before['documents']],
                         [(d['collection'], d['document_id']) for d in after['documents']])

    def test_existing_uid_and_match_preserved(self):
        evidence, match_id = preview_fixture()
        before = build(evidence, match_id)
        old = next(d for d in before['documents'] if d['collection'] == 'dMST')
        old['data'].update(uid='original-uid', Match=20)
        evidence['target_existing']['dMST'] = [{'id': 'original-document', 'data': old['data']}]
        result = next(d for d in build(evidence, match_id)['documents']
                      if d['collection'] == 'dMST' and d['data']['t_code'] == old['data']['t_code'])
        self.assertEqual(result['document_id'], 'original-document')
        self.assertEqual(result['data']['uid'], 'original-uid')
        self.assertEqual(result['data']['Match'], 20)

    def test_ambiguous_existing_document_blocks(self):
        evidence, match_id = preview_fixture()
        old = next(d for d in build(evidence, match_id)['documents'] if d['collection'] == 'dMST')
        evidence['target_existing']['dMST'] = [{'id': str(n), 'data': old['data']} for n in range(2)]
        report = build(evidence, match_id)
        self.assertFalse(report['validation_passed'])
        self.assertTrue(any('ambiguous' in error for error in report['errors']))

    def test_stale_ratings_and_nonfinal_matches_block(self):
        for field, value in [('ratingBasedOn', 0), ('status', 'inputting')]:
            evidence, match_id = preview_fixture()
            evidence['source_recordings'][0]['recording'][field] = value
            self.assertFalse(build(evidence, match_id)['validation_passed'])

    def test_deleted_or_duplicate_sides_block(self):
        evidence, match_id = preview_fixture()
        evidence['source_recordings'] = [evidence['source_recordings'][0]] * 2
        self.assertFalse(build(evidence, match_id)['validation_passed'])

    def test_kpi_difference_blocks_without_rewriting_source(self):
        evidence, match_id = preview_fixture()
        evidence['source_recordings'][0]['recording']['kpi']['DTP'] += 1
        prior = deepcopy(evidence)
        result = build(evidence, match_id)
        self.assertFalse(result['validation_passed'])
        self.assertEqual(evidence, prior)

    def test_contract_matches_date_and_league(self):
        evidence, _ = preview_fixture()
        match = evidence['source_recordings'][0]['match']
        contracts = [{'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023.01.01', 'to': '2023.08.13', 'no': '10'},
                     {'teamId': 'E-H', 'leagueId': 'CUP', 'from': '2023.08.01', 'to': None, 'no': '20'},
                     {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023.08.14', 'to': None, 'no': '30'}]
        chosen = select_contract(contracts, match, 'E-H', JpdDidData._contract_covers_match_date)
        self.assertEqual(chosen['no'], '10')

    def test_history_preserves_existing_and_excludes_national(self):
        contracts = [{'teamId': 'E-OLD', 'no': '9', 'from': '2020', 'competitionType': 'league'},
                     {'teamId': 'N-KR', 'no': '7', 'from': '2021', 'competitionType': 'national'},
                     {'teamId': 'E-NEW', 'no': '10', 'from': '2022', 'competitionType': 'league'}]
        self.assertEqual(history('E-OLD9,E-OLD9', contracts, {}, 'league'), 'E-OLD9,E-NEW10')

    def test_player_projection_uses_manual_id_contract_and_omits_unused_fields(self):
        evidence, match_id = preview_fixture()
        item = evidence['source_recordings'][0]
        for row in item['children']['records']:
            row['data']['playerId'] = '0000000007'
        computed = calculate_kpis(source_records(item))
        item['recording']['kpi'] = computed.team_kpi
        item['children']['playerStats'] = [{'id': '0000000007', 'data': {
            **computed.player_kpis['0000000007'], 'ratingBasedOn': 1,
            'apx': 70, 'tpx': 60, 'fpx': 50, 'jmx': 10, 'apxGrade': 'B', 'tpxGrade': 'C', 'fpxGrade': 'D'}}]
        evidence['player_profiles']['0000000007'] = {'name': 'Player', 'birth': '2000-01-02'}
        item['recording']['lineup']['0000000007'] = {'type': 'START', 'slot': 'start', 'pos': 'MF'}
        evidence['player_contracts']['0000000007'] = [
            {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023-01-01', 'to': None, 'no': '7', 'pos': 'MF'}]
        report = build(evidence, match_id)
        self.assertTrue(report['validation_passed'], report['errors'])
        player = next(d['data'] for d in report['documents'] if d['collection'] == 'Player')
        self.assertEqual(player['p_id'], 7)
        self.assertEqual(player['p_birth'], '2000.01.02')
        self.assertEqual(player['pt_begin'], '2023.01.01')
        # Shirt number 7 is not a legacy registration identifier.
        self.assertEqual(player['p_id_old'], '')
        self.assertFalse(any(d['collection'] == 'playerMST' for d in report['documents']))
        vibe = next(d['data'] for d in report['documents'] if d['collection'] == 'vibePlayer')
        self.assertEqual(vibe['P-BAP'], computed.player_kpis['0000000007']['DTB'])
        self.assertEqual(vibe['gp_type'], 'KY')

    def test_player_game_type_uses_actual_substitute_appearance(self):
        self.assertEqual(player_game_type({'type': 'START', 'slot': 'gk'}, 'GK'), 'GK')
        self.assertEqual(player_game_type({'type': 'START'}, 'MF'), 'KY')
        self.assertEqual(player_game_type({'type': 'BENCH', 'inHalf': 'H2', 'inSeconds': 0}, 'MF'), 'ST')
        self.assertIsNone(player_game_type({'type': 'BENCH', 'inHalf': None, 'inSeconds': None}, 'MF'))

    def test_manager_projection_uses_coach_round_identity_and_names(self):
        row = {'plSeason': '2023-2024', 'round': 1, 'teamId': 'E-AR', 'coachId': '32',
               'coachName': '미켈 아르테타', 'coachNameEn': 'Mikel Arteta', 'status': 'MANAGER',
               'from': '2023.08.01', 'to': '2024.05.31'}
        result = manager_projection(row, {'IDX_CODE': 'ARSX'}, '아스널')
        self.assertEqual(result['m_id'], 32)
        self.assertEqual(result['Manager_KR'], '미켈 아르테타')
        self.assertEqual(result['Manager_EN'], 'Mikel Arteta')
        self.assertEqual(result['Status_KR'], '정식')
        self.assertEqual(result['gm_date'], '2023.08.01')


# ==========================================================================
# season
# ==========================================================================


class SeasonAcceptanceTests(unittest.TestCase):
    def test_source_facts_and_saved_ratings_pass_together(self):
        items, codes, slots = aggregate_fixture()
        result = validate_aggregate_links(build_aggregates(items, codes, slots), items, codes, slots)
        self.assertTrue(result['passed'], result)
        self.assertGreater(result['rating_checks_count'], 60)

    def test_changed_saved_rating_link_fails(self):
        items, codes, slots = aggregate_fixture()
        for collection, field in [('mMST', 'H-FX'), ('pMST', 'gi_score'), ('cAVG', 'C1-AVG'),
                                  ('rAVG', 'MH1-IDX'), ('sAVG', 'AI Rating'), ('rank', 'RAV20')]:
            with self.subTest(collection=collection):
                generated = build_aggregates(items, codes, slots)
                next(d for d in generated['documents'] if d['collection'] == collection)['data'][field] += 1
                result = validate_aggregate_links(generated, items, codes, slots)
                self.assertFalse(result['passed'])
                self.assertTrue(result['source_facts']['passed'])
                self.assertEqual(result['rating_checks_failed'], 1)

    def test_current_rank_uses_global_team_code_without_season_position(self):
        items, codes, slots = aggregate_fixture()
        for row in codes:
            row['data']['PlSeason'] = None
        generated = build_aggregates(items, codes, slots)
        result = validate_aggregate_links(generated, items, codes, slots)
        self.assertTrue(result['passed'])
        self.assertTrue(result['source_facts']['passed'])
        self.assertEqual({d['collection'] for d in generated['documents']}, {'mMST', 'pMST', 'cAVG', 'rAVG', 'sAVG', 'rank'})
        self.assertTrue(generated['complete'])
        self.assertFalse(generated['blocked'])

    def test_invalid_numeric_source_stays_visible_in_strict_json(self):
        encoded = encode({'metric': float('nan')})
        self.assertEqual(encoded['metric'], {'__nonfinite_float__': 'nan'})
        json.dumps(encoded, allow_nan=False)

    def test_other_season_legacy_nan_and_round_positions_do_not_pollute_scope(self):
        existing = {'Player': [{'id': 'other', 'data': {'PlSeason': '2024-2025'}}],
                    'playerDB': [{'id': 'invalid', 'data': {'P-6': {'__nonfinite_float__': 'nan'}}}],
                    'dMST': [{'id': 'round2', 'data': {'gm_round': 2, 'Match': 1}}]}
        scoped = match_target_scope(existing, {'seasonId': '20232024', 'round': 1})
        self.assertEqual(scoped, {'Player': [], 'playerDB': [], 'dMST': []})


# ==========================================================================
# sql_details
# ==========================================================================

def test_tactic_selection_keeps_complete_shot_and_goal_sequences_only():
    evidence, _ = preview_fixture()
    item = evidence['source_recordings'][0]
    cases = [
        ('possession', 'ordinary', 'UTP', 'P', {}),
        ('flag-only', 'stale-dtp', 'DTP', 'P', {}),
        ('isolated-shot', 'stp', 'STP', 'S', {'shot': True}),
        ('orphan-pass', 'missing-master', None, 'P', {}),
        ('orphan-shot', 'missing-master', None, 'S', {'shot': True}),
        ('own', 'own-path', 'UPP', 'S', {'goal': True}),
    ]
    item['children']['records'] = [
        {'id': ident, 'data': {'half': 'H1', 'halfSeconds': 10+n, 'seq': n,
         'act': act, 'res': 'G' if ident == 'own' else 'O', 'area': 2,
         'playerId': 'OWN' if ident == 'own' else None,
         'legacyPathId': path, 'legacyPathType': kind, 'legacyKpiFlags': flags}}
        for n, (ident, path, kind, act, flags) in enumerate(cases)]
    records = source_records(item)
    assert tactic_record_ids(records, calculate_kpis(records)) == {
        'isolated-shot', 'orphan-pass', 'orphan-shot', 'own'}
    own = item['children']['records'][-1]
    assert tactic_projection(item, own, '69157471581173.21631899')['p_id'] == 'OWN'
    assert tactic_projection(item, own, '69157471581173.21631899')['gt_id'] == '69157471581173.21631899'


def test_tactic_binding_preserves_distinct_simultaneous_positions():
    evidence, mid = preview_fixture()
    old = next(d for d in build(evidence, mid)['documents']
               if d['collection'] == 'TACTIC' and d['data']['gr_act_code'] == 'P'
               and d['data']['t_code'] == 'HX')
    evidence['target_existing']['TACTIC'] = [{'id': 'legacy-pass', 'data': old['data']}]
    item = next(i for i in evidence['source_recordings'] if i['side'] == 'H')
    duplicate = deepcopy(item['children']['records'][0])
    duplicate['id'] = 'pass-other'
    duplicate['data']['posX'] = 99
    item['children']['records'].append(duplicate)
    kpi = calculate_kpis(source_records(item)).team_kpi
    item['recording']['kpi'] = kpi
    item['recording']['teamRating'].update(apx=kpi['DAP']/4, tpx=kpi['DTP']/12*100,
        fpx=(min(kpi['SHOT']/15*100,99.9)+min(kpi['GOAL']/3*100,99.9))/2)
    report = build(evidence, mid)
    assert report['validation_passed'], report['errors']
    passes = [d for d in report['documents'] if d['collection'] == 'TACTIC'
              and d['data']['t_code'] == 'HX' and d['data']['gr_act_code'] == 'P']
    assert len(passes) == 2
    assert len({d['document_id'] for d in passes}) == 2
    assert any(d['document_id'] == 'legacy-pass' for d in passes)


@pytest.mark.parametrize('change', ['coordinates', 'player', 'clock'])
def test_tactic_link_preserves_legacy_id_and_uid_after_raw_edits(change):
    evidence, mid = preview_fixture()
    original = next(d for d in build(evidence, mid)['documents']
                    if d['collection'] == 'TACTIC' and d['data']['t_code'] == 'HX'
                    and d['data']['gr_act_code'] == 'P')
    legacy = deepcopy(original['data'])
    legacy.pop(delivery.TACTIC_SOURCE_FIELD)
    legacy.update(uid='original-legacy-uid', manualLabel='keep')
    evidence['target_existing']['TACTIC'] = [{'id': 'legacy-pass', 'data': legacy}]
    first = build(evidence, mid)
    assert first['validation_passed'], first['errors']
    linked = next(d for d in first['documents'] if d['document_id'] == 'legacy-pass')
    assert linked['data']['DID_RECORD_PATH'] == f'matches/{mid}/recordings/H/records/pass'
    evidence['target_existing']['TACTIC'][0]['data'] = deepcopy(linked['data'])
    record = next(i for i in evidence['source_recordings'] if i['side'] == 'H')['children']['records'][0]
    if change == 'coordinates':
        record['data'].update(posX=73, posY=23, shootPosX=42, shootPosY=17)
    elif change == 'player':
        record['data']['playerId'] = 'OWN'
    else:
        record['data']['halfSeconds'] = 298
    result = build(evidence, mid)
    assert result['validation_passed'], result['errors']
    updated = next(d for d in result['documents'] if d['document_id'] == 'legacy-pass')
    assert updated['data']['DID_RECORD_PATH'] == linked['data']['DID_RECORD_PATH']
    assert updated['data']['uid'] == 'original-legacy-uid'
    assert updated['data']['manualLabel'] == 'keep'
    if change == 'player':
        assert updated['data']['p_id'] == 'OWN'
    elif change == 'clock':
        assert updated['data']['gr_half_seconds'] == 298
    else:
        assert updated['data']['gr_pos_x'] == pitch_coordinate(73, 971)
        assert updated['data']['gr_shoot_pos_x'] == 42


def _linked_tactic_event():
    return dict(gm_id='match', t_code='TEAM', gr_half='H1', gr_half_seconds=5,
                gt_id='new-path', p_id='7157', gr_act_code='S', gr_res_code='G',
                gr_pos_x=20, gr_pos_y=30, gr_shoot_pos_x=40, gr_shoot_pos_y=50,
                DID_RECORD_PATH='matches/match/recordings/A/records/record1')


def test_tactic_link_uses_raw_id_when_player_path_and_coordinates_change():
    event = _linked_tactic_event()
    rows = [{'id': 'legacy-id', 'data': dict(event, p_id='3567', gt_id='old-path',
                                           gr_pos_x=99, gr_shoot_pos_y=12,
                                           gr_half_seconds=10, gr_act_code='H')}]
    assert delivery.matching_rows('TACTIC', event, rows) == rows


def test_tactic_bootstraps_unique_legacy_record_despite_player_or_coordinate_edits():
    event = _linked_tactic_event()
    old = dict(event, p_id='3567', gt_id='old-path', gr_pos_x=99)
    old.pop(delivery.TACTIC_SOURCE_FIELD)
    rows = [{'id': 'legacy-id', 'data': old}]
    counts = {delivery.tactic_legacy_key(event): 1}
    assert delivery.matching_rows('TACTIC', event, rows, tactic_source_counts=counts) == rows
    assert not delivery.matching_rows('TACTIC', event, rows)


@pytest.mark.parametrize('case', [
    ('0013', 'H', '7466', 'S', 'H1', 843, 11, 194, 'B', 424, 276),
    ('0016', 'A', '7125', 'H', 'H2', 2926, 120, 270, 'LX', 0, 0),
])
def test_tactic_bootstraps_result_corrections_before_first_source_link(case):
    number, side, pid, act, half, seconds, x, y, result, sx, sy = case
    evidence, _ = preview_fixture()
    mid = '20262027eplj2rgn13na28rd2b8q' + number
    item = next(i for i in evidence['source_recordings'] if i['side'] == side)
    item['match_id'] = mid
    item['recording']['halves']['H1']['seconds'] = 2832
    raw = {'id': 'original-sql-record', 'data': {
        'half': half, 'halfSeconds': seconds, 'seq': 0, 'act': act, 'res': result,
        'area': 2, 'playerId': pid.zfill(10), 'posX': x / 971 * 100,
        'posY': y / 634 * 100, 'shootPosX': sx, 'shootPosY': sy,
        'legacyPathId': 'corrected-path', 'legacyKpiFlags': {'shot': True}}}
    item['children']['records'] = [raw]
    event = dict(tactic_projection(item, raw, 'corrected-path'), t_code=side + 'X',
                 DID_RECORD_PATH=delivery.tactic_record_path(mid, side, raw['id']))
    old = dict(event, gr_res_code='O', gt_id='original-path', gr_pos_x=x, gr_pos_y=y,
               gr_shoot_pos_x=0, gr_shoot_pos_y=0)
    old.pop(delivery.TACTIC_SOURCE_FIELD)
    rows = [{'id': 'legacy-tactic-id', 'data': old}]
    counts = delivery.tactic_legacy_source_counts(evidence, mid)
    assert counts[delivery.tactic_result_change_key(event)] == 1
    assert delivery.matching_rows('TACTIC', event, rows, tactic_source_counts=counts) == rows
    assert not delivery.matching_rows('TACTIC', event, rows)


@pytest.mark.parametrize('changed', [
    {'p_id': '9999'}, {'gr_pos_x': 99}, {'gr_pos_y': 99}, {'gr_area_code': 8},
    {'gr_act_code': 'H'}, {'gr_half_seconds': 10}, {'gr_pos_x': None}, {'p_id': '\\N'},
])
def test_tactic_result_correction_requires_unchanged_actor_clock_action_and_start(changed):
    event = dict(_linked_tactic_event(), gr_area_code=2)
    old = dict(event, gr_res_code='O', gt_id='old-path', **changed)
    old.pop(delivery.TACTIC_SOURCE_FIELD)
    counts = {delivery.tactic_legacy_key(event): 1, delivery.tactic_result_change_key(event): 1}
    assert not delivery.matching_rows('TACTIC', event, [{'id': 'old', 'data': old}],
                                      tactic_source_counts=counts)


@pytest.mark.parametrize('sources,targets', [(2, 1), (1, 2)])
def test_tactic_result_correction_does_not_guess_between_duplicate_events(sources, targets):
    event = dict(_linked_tactic_event(), gr_area_code=2)
    old = dict(event, gr_res_code='O', gt_id='old-path')
    old.pop(delivery.TACTIC_SOURCE_FIELD)
    counts = {delivery.tactic_legacy_key(event): 1,
              delivery.tactic_result_change_key(event): sources}
    rows = [{'id': str(n), 'data': dict(old, gr_res_code='O' if n == 0 else 'RX')}
            for n in range(targets)]
    assert not delivery.matching_rows('TACTIC', event, rows, tactic_source_counts=counts)


def test_tactic_result_correction_does_not_reassign_a_foreign_did_link():
    event = dict(_linked_tactic_event(), gr_area_code=2)
    old = dict(event, gr_res_code='O', gt_id='old-path',
               DID_RECORD_PATH='matches/match/recordings/A/records/other')
    counts = {delivery.tactic_legacy_key(event): 1, delivery.tactic_result_change_key(event): 1}
    assert not delivery.matching_rows('TACTIC', event, [{'id': 'old', 'data': old}],
                                      tactic_source_counts=counts)


def test_tactic_result_correction_counts_unselected_raw_at_same_actor_and_position():
    evidence, mid = preview_fixture()
    item = next(i for i in evidence['source_recordings'] if i['side'] == 'H')
    row = item['children']['records'][0]
    row['data']['playerId'] = '0000007466'
    duplicate = deepcopy(row)
    duplicate['id'] = 'unselected-same-clock'
    duplicate['data']['res'] = 'B'
    duplicate['data']['legacyKpiFlags'] = {'shot': False}
    item['children']['records'].append(duplicate)
    projected = dict(tactic_projection(item, row, 'path'), t_code='HX')
    counts = delivery.tactic_legacy_source_counts(evidence, mid)
    assert counts[delivery.tactic_result_change_key(projected)] == 2


def test_tactic_result_correction_updates_legacy_document_and_links_latest_once():
    evidence, mid = preview_fixture()
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F', tpxGrade='F', fpxGrade='F')
    home = next(i for i in evidence['source_recordings'] if i['side'] == 'H')
    home['children']['records'][0]['data']['playerId'] = 'OWN'
    def generate():
        return delivery.generate_delivery(evidence, evidence['did_matches'], [], {},
                                          {'documents': [], 'new_season': False}, match_only=True)
    initial = generate()
    assert initial['validation_passed'], initial['errors']
    corrected_id = None
    for doc in initial['documents']:
        old = deepcopy(doc['data'])
        if doc['collection'] == 'TACTIC':
            old.pop(delivery.TACTIC_SOURCE_FIELD)
            if old['t_code'] == 'HX' and old['gr_act_code'] == 'P':
                old.update(gr_res_code='B', gt_id='outdated-path', uid='keep-original-uid')
                corrected_id = doc['document_id']
        evidence['target_existing'].setdefault(doc['collection'], []).append(
            {'id': doc['document_id'], 'data': old})
    result = generate()
    assert result['validation_passed'], result['errors']
    corrected = next(d for d in result['documents'] if d['document_id'] == corrected_id)
    assert corrected['data']['gr_res_code'] == 'O'
    assert corrected['data']['uid'] == 'keep-original-uid'
    assert corrected['data']['DID_RECORD_PATH'] == f'matches/{mid}/recordings/H/records/pass'
    for doc in result['documents']:
        row = next(r for r in evidence['target_existing'][doc['collection']] if r['id'] == doc['document_id'])
        row['data'] = deepcopy(doc['data'])
    repeated = generate()
    assert repeated['validation_passed'], repeated['errors']
    delivery.retain_changed_documents(repeated, evidence['target_existing'])
    assert not repeated['documents']


@pytest.mark.parametrize('sources,targets', [(2, 1), (1, 2)])
def test_tactic_does_not_guess_first_link_for_simultaneous_records(sources, targets):
    event = _linked_tactic_event()
    old = dict(event, p_id='3567', gr_pos_x=99)
    old.pop(delivery.TACTIC_SOURCE_FIELD)
    rows = [{'id': str(n), 'data': old} for n in range(targets)]
    assert not delivery.matching_rows('TACTIC', event, rows,
        tactic_source_counts={delivery.tactic_legacy_key(event): sources})


def test_tactic_bootstrap_counts_raw_outside_selected_shooting_sequences():
    evidence, mid = preview_fixture()
    item = next(i for i in evidence['source_recordings'] if i['side'] == 'H')
    duplicate = deepcopy(item['children']['records'][0])
    duplicate['id'] = 'other-possession'
    duplicate['data']['playerId'] = 'OWN'
    item['children']['records'].append(duplicate)
    counts = delivery.tactic_legacy_source_counts(evidence, mid)
    projected = dict(tactic_projection(item, duplicate, 'different-path'), t_code='HX')
    assert counts[delivery.tactic_legacy_key(projected)] == 2


@pytest.mark.parametrize('path', ['wrong', 3, 'matches/other/recordings/A/records/record1',
                                 'matches/match/recordings/X/records/record1',
                                 'matches/match/recordings/A/records/'])
def test_tactic_rejects_invalid_or_cross_match_source_paths(path):
    event = dict(_linked_tactic_event(), DID_RECORD_PATH=path)
    with pytest.raises(ValueError, match='Invalid DID TACTIC'):
        delivery.matching_rows('TACTIC', event, [])


def test_tactic_cannot_reassign_a_document_linked_to_another_raw_record():
    event = _linked_tactic_event()
    rows = [{'id': 'other-record', 'data': dict(event,
        DID_RECORD_PATH='matches/match/recordings/A/records/record2')}]
    with pytest.raises(ValueError, match='different DID record'):
        delivery.matching_rows('TACTIC', event, rows)


def test_tactic_link_cannot_reassign_another_match_even_if_path_was_copied():
    event = _linked_tactic_event()
    with pytest.raises(ValueError, match='destination match'):
        delivery.matching_rows('TACTIC', event, [{'id': 'bad-link', 'data': dict(event, gm_id='other')}])


def test_tactic_duplicate_source_links_remain_ambiguous():
    event = _linked_tactic_event()
    rows = [{'id': str(n), 'data': dict(event, gr_pos_x=n)} for n in range(2)]
    assert delivery.matching_rows('TACTIC', event, rows) == rows


def test_tactic_stable_destination_id_cannot_overwrite_a_foreign_source_link():
    evidence, mid = preview_fixture()
    original = next(d for d in build(evidence, mid)['documents'] if d['collection'] == 'TACTIC')
    old = dict(original['data'], DID_RECORD_PATH=f'matches/{mid}/recordings/A/records/unrelated',
               gr_half_seconds=999)
    evidence['target_existing']['TACTIC'] = [{'id': original['document_id'], 'data': old}]
    result = build(evidence, mid)
    assert not result['validation_passed']
    assert any('different DID record' in error for error in result['errors'])


def test_tactic_source_link_backfill_is_sent_once_with_latest_and_keeps_legacy_ids():
    evidence, mid = preview_fixture()
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F', tpxGrade='F', fpxGrade='F')
    def generate():
        return delivery.generate_delivery(evidence, evidence['did_matches'], [], {},
                                          {'documents': [], 'new_season': False}, match_only=True)
    initial = generate()
    assert initial['validation_passed'], initial['errors']
    for doc in initial['documents']:
        value = deepcopy(doc['data'])
        if doc['collection'] == 'TACTIC':
            value.pop(delivery.TACTIC_SOURCE_FIELD)
        evidence['target_existing'].setdefault(doc['collection'], []).append(
            {'id': doc['document_id'], 'data': value})
    first = generate()
    assert first['validation_passed'], first['errors']
    delivery.retain_changed_documents(first, evidence['target_existing'])
    assert len(first['documents']) == 4
    assert {d['collection'] for d in first['documents']} == {'TACTIC'}
    for doc in first['documents']:
        old = next(r for r in evidence['target_existing']['TACTIC'] if r['id'] == doc['document_id'])
        assert old['data']['uid'] == doc['data']['uid']
        old['data'] = deepcopy(doc['data'])
    second = generate()
    assert second['validation_passed'], second['errors']
    delivery.retain_changed_documents(second, evidence['target_existing'])
    assert not second['documents']


def test_tactic_deleted_raw_record_still_requires_reviewed_reconciliation():
    evidence, mid = preview_fixture()
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F', tpxGrade='F', fpxGrade='F')
    def generate():
        return delivery.generate_delivery(evidence, evidence['did_matches'], [], {},
                                          {'documents': [], 'new_season': False}, match_only=True)
    initial = generate()
    for doc in initial['documents']:
        evidence['target_existing'].setdefault(doc['collection'], []).append(
            {'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    item = next(i for i in evidence['source_recordings'] if i['side'] == 'H')
    item['children']['records'].pop(0)
    kpi = calculate_kpis(source_records(item)).team_kpi
    item['recording']['kpi'] = kpi
    item['recording']['teamRating']['apx'] = kpi['DAP'] / 4
    result = generate()
    assert not result['validation_passed']
    assert any('TACTIC: 1 unmatched target documents' in error for error in result['errors'])
    assert all(doc.get('action') != 'delete' for doc in result['documents'])


def test_sql_tactic_excludes_non_shooting_paths_but_preserves_own_identity():
    game, infos, children, codes = sql_fixture()
    goal = children['H']['ff_game_record'][0]
    goal['p_id'] = 'OWN'
    children['H']['ff_game_record'].append({**goal, 'gr_id': 'ordinary', 'gt_id': 'ordinary',
        'p_id': '0000000001', 'gr_is_sht': 0, 'gr_is_gol': 0})
    children['H']['ff_game_path'].append({'gt_id': 'ordinary', 'gt_utp': 1})
    report = build_details(game, infos, children, codes)
    assert report['available_source_validation_passed'], report['errors']
    tactic = [d['data'] for d in report['documents'] if d['collection'] == 'TACTIC']
    assert len(tactic) == 1
    assert tactic[0]['p_id'] == 'OWN'


def sql_fixture():
    _, codes, _ = aggregate_fixture()
    game = {'gm_id':'20242025fixture','gm_round':1,'gm_date':'2024.08.12','gm_h_t_code':'T01','gm_a_t_code':'T02'}
    infos, children = [], {}
    for side in ('H','A'):
        info = {'gi_id':side,'gi_write_code':side,'gi_h1_seconds':2900,**{field:0 for field in TEAM_COLUMNS.values()}}
        if side=='H':
            for key, value in {'TAP':1,'DAP':1,'SHOT':1,'GOAL':1,'DTP':1,'BAP':1}.items(): info[TEAM_COLUMNS[key]]=value
        infos.append(info)
        children[side]={'ff_game_record':[],'ff_game_path':[],'ff_game_bap':[],'ff_game_player':[]}
    record={'gr_id':'goal','gr_half':'H1','gr_half_seconds':300,'gt_id':'path','p_id':'0000000001','gr_is_tap':1,
            'gr_is_sht':1,'gr_is_gol':1,'gr_area_code':2,'gr_pos_x':971,'gr_pos_y':634,'gr_res_code':'G','gr_act_code':'S'}
    children['H']['ff_game_record']=[record]
    children['H']['ff_game_path']=[{'gt_id':'path','gt_ctp':1}]
    children['H']['ff_game_bap']=[{'gr_half':'1','gr_half_seconds':299}]
    return game, infos, children, codes


def test_sql_detail_intervals_and_raw_coordinates_without_fabricating_ratings():
    report=build_details(*sql_fixture())
    assert report['available_source_validation_passed'], report
    shot=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_SHOT')
    assert shot['SHOT-H1-5-10']==1
    assert not any(k.startswith('BAP-') for k in shot)
    tactic=next(d['data'] for d in report['documents'] if d['collection']=='TACTIC')
    assert tactic['gr_pos_x']==971
    assert tactic['p_id']=='1'
    assert not report['ready_for_write']
    assert not any(d['collection'] in ('vibePlayer','Manager','Player','multiSheet_JMX') for d in report['documents'])


def test_sql_detail_rebuilds_totals_instead_of_trusting_sql_summary():
    game, infos, children, codes=sql_fixture()
    infos[0]['gi_ctp']=2
    report=build_details(game,infos,children,codes)
    assert report['available_source_validation_passed']
    dmst=next(d['data'] for d in report['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')
    assert dmst['DTP']==1
    children['H']['ff_game_record'][0]['gr_half']='4'
    excluded = build_details(game,infos,children,codes)
    assert not excluded['errors']


def test_sql_own_goal_contributes_to_team_intervals_but_not_player_goal():
    game, infos, children, codes=sql_fixture()
    children['H']['ff_game_record'][0]['p_id']='OWN'
    report=build_details(game,infos,children,codes)
    assert report['available_source_validation_passed']
    assert not any(d['collection']=='playerGoal' for d in report['documents'])
    wide=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_ALL' and d['data']['team_type']=='HOME')
    assert sum(v for k,v in wide.items() if k.startswith('GOAL-H'))==1
    assert next(d['data'] for d in report['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')['OG']==1
    timeline=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_GOAL-시간' and d['data']['team_type']=='HOME')
    assert timeline['GOAL1']=='H1_OG_300'
    assert all(timeline[f'GOAL{n}']=='\\N' for n in range(2,11))


def test_sql_ssr_carries_first_half_and_timeline_orders_own_goals_with_normal_goals():
    game,infos,children,codes=sql_fixture()
    goal=children['H']['ff_game_record'][0]
    children['H']['ff_game_record'].extend([
        {**goal,'gr_id':'late-goal','gr_half':'H2','gr_half_seconds':600,'gr_is_sht':1},
        {**goal,'gr_id':'own-goal','gr_half':'H2','gr_half_seconds':300,'p_id':'OWN','gr_is_sht':0},
    ])
    report=build_details(game,infos,children,codes)
    assert report['available_source_validation_passed'],report['errors']
    wide=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_ALL' and d['data']['team_type']=='HOME')
    assert wide['SSR-H2-0-5']==1
    assert wide['SSR-H2-5-10']==1
    assert wide['SSR-H2-10-15']==1
    assert sum(v for k,v in wide.items() if k.startswith('GOAL-H'))==3
    timeline=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_GOAL-시간' and d['data']['team_type']=='HOME')
    assert [timeline[f'GOAL{n}'] for n in range(1,5)]==['H1_300','H2_OG_300','H2_600','\\N']
    assert len([d for d in report['documents'] if d['collection']=='playerGoal'])==2


@pytest.mark.parametrize('seconds,total_seconds', [(0,0),(1,1),(4,3064),(1,2755)])
def test_incomplete_half_never_becomes_a_real_event_or_player_kpi(seconds,total_seconds):
    game,infos,children,codes=sql_fixture()
    valid=children['H']['ff_game_record'][0]
    valid['gr_is_tmp']=1
    invalid={**valid,'gr_id':'incomplete','gr_half':'','gr_half_seconds':seconds,
             'gr_seconds':total_seconds,'gt_id':'abandoned','p_id':'0000000001'}
    children['H']['ff_game_record'].append(invalid)
    children['H']['ff_game_path'].append({'gt_id':'abandoned','gt_ctp':1})
    children['H']['ff_game_player']=[{'p_id':'0000000001','gp_tap':999}]
    original=deepcopy(children)
    report=build_details(game,infos,children,codes)
    assert report['available_source_validation_passed']
    assert children==original
    assert len([d for d in report['documents'] if d['collection']=='TACTIC'])==1
    dmst=next(d['data'] for d in report['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')
    assert dmst['DAP']==1 and dmst['DTP']==1 and dmst['gi_tmp']==1
    player=next(d['data'] for d in report['documents'] if d['collection']=='playerMST')
    assert player['P-DB12']==1 and player['P-DB17']==1
    request=rating_input(game,infos[0],[{'p_id':'0000000001',**{v:player['P-DB'+str(k)] for k,v in PLAYER_COLUMNS.items()}}],report)
    assert request['teamKpi']['DAP']==1 and request['teamKpi']['DTP']==1
    assert request['teamKpi5min'][-1]['DAP']==1
    assert request['playerKpis'][0]['DAP']==1


def test_orphan_dtp_paths_do_not_create_interval_or_total_counts():
    game,infos,children,codes=sql_fixture()
    children['H']['ff_game_path'].extend([{'gt_id':'orphan1','gt_ctp':1,'gt_ttp':1},
                                        {'gt_id':'orphan2','gt_ctp':1,'gt_ttp':1}])
    infos[0]['gi_ctp']=3
    report=build_details(game,infos,children,codes)
    assert report['available_source_validation_passed']
    dtp=next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_DTP' and d['data']['team_type']=='HOME')
    assert sum(v for k,v in dtp.items() if k.startswith('DTP-H'))==1
    assert not report['errors']


def test_preview_excludes_incomplete_events_from_details_and_player_flags():
    evidence,mid=preview_fixture()
    original=build(evidence,mid)
    item=evidence['source_recordings'][0]
    invalid=deepcopy(item['children']['records'][0])
    invalid['id']='incomplete'
    invalid['data'].update(half='',halfSeconds=4)
    item['children']['records'].append(invalid)
    result=build(evidence,mid)
    assert result['validation_passed'], result['errors']
    assert result['documents']==original['documents']
    assert len(item['children']['records'])>len(source_records(item))



@pytest.mark.parametrize('player_id', ['0000000999','newDidRegisteredPlayer'])
def test_registered_player_without_any_match_stats_is_preserved(player_id):
    evidence,mid=preview_fixture()
    evidence['player_profiles'][player_id]={'name':'Registered','currentTeamId':'E-H'}
    original=deepcopy(evidence)
    first=build(evidence,mid); second=build(evidence,mid)
    assert first['validation_passed'],first['errors']
    player=next(d for d in first['documents'] if d['collection']=='Player')
    assert player['data']['t_code']=='E-H'
    assert player['data']['p_name']=='Registered'
    assert player['data']['pt_begin']=='0000.00.00' and player['data']['pt_end']=='9999.99.99'
    assert not any(d['collection'] in ('vibePlayer','playerMST') for d in first['documents'])
    assert first['documents']==second['documents'] and evidence==original
    for doc in first['documents']:
        validate_document(doc)


def test_unused_bench_retains_identity_without_match_date_contract_or_rating():
    evidence,mid=preview_fixture(); pid='0000000999'
    evidence['player_profiles'][pid]={'name':'Bench'}
    evidence['player_contracts'][pid]=[{'teamId':'E-H','leagueId':'EPL','from':'2020-01-01','to':'2020-06-30'}]
    item=evidence['source_recordings'][0]
    item['recording']['lineup'][pid]={'type':'BENCH','slot':'bench'}
    item['children']['playerStats'].append({'id':pid,'data':{k:0 for k in PLAYER_MST_KPI.values()}})
    result=build(evidence,mid)
    assert result['validation_passed'],result['errors']
    assert next(d['data'] for d in result['documents'] if d['collection']=='Player')['pt_end']=='2020.06.30'
    assert not any(d['collection']=='playerMST' for d in result['documents'])
    assert not any(d['collection']=='vibePlayer' for d in result['documents'])


def test_new_player_identity_merge_preserves_destination_id_and_manual_fields():
    evidence,mid=preview_fixture();pid='newDidPlayer'
    evidence['player_profiles'][pid]={'name':'New','currentTeamId':'E-H'}
    first=build(evidence,mid)
    player=next(d for d in first['documents'] if d['collection']=='Player')
    evidence['target_existing']['Player']=[{'id':'manual-existing','data':{**player['data'],'uid':'keep-uid','manualNote':'keep'}}]
    second=build(evidence,mid)
    generated=next(d for d in second['documents'] if d['collection']=='Player')
    assert generated['document_id']=='manual-existing' and generated['data']['uid']=='keep-uid'
    assert generated['data']['manualNote'] == 'keep'
    evidence['target_existing']['Player'][0]['data'].pop('DID_PLAYER_ID')
    assert not build(evidence,mid)['validation_passed']


def test_actual_appearance_still_requires_match_date_contract_even_with_zero_kpi():
    evidence,mid=preview_fixture();pid='0000000999'
    evidence['player_profiles'][pid]={'name':'Starter','currentTeamId':'E-H'}
    item=evidence['source_recordings'][0]
    item['recording']['lineup'][pid]={'type':'START','slot':'start','pos':'MF'}
    item['children']['playerStats'].append({'id':pid,'data':{k:0 for k in PLAYER_MST_KPI.values()}})
    result=build(evidence,mid)
    assert any(d['collection']=='Player' for d in result['documents'])
    assert not result['validation_passed']
    assert any('no match-date contract' in e for e in result['errors'])


def test_explicit_end_date_wins_over_null_for_the_same_did_contract_identity():
    evidence,mid=preview_fixture();pid='0000000999'
    evidence['player_profiles'][pid]={'name':'Registered','currentTeamId':'E-H'}
    evidence['player_contracts'][pid]=[
        {'teamId':'E-H','leagueId':'EPL','from':'2020-01-01','to':None,'no':'11','pos':'FW'},
        {'teamId':'E-H','leagueId':'EPL','from':'2020-01-01','to':'2026-09-02','no':'11','pos':'FW'}]
    result=build(evidence,mid)
    assert result['validation_passed'], result['errors']
    player = next(d['data'] for d in result['documents'] if d['collection']=='Player' and d['data']['p_id']==999)
    assert player['pt_end']=='2026.09.02'



def test_new_did_player_links_master_tactic_and_appearance_to_same_identity():
    evidence,mid=preview_fixture();pid='newDidAppearance'
    item=evidence['source_recordings'][0]
    for row in item['children']['records']: row['data']['playerId']=pid
    computed=calculate_kpis(source_records(item))
    item['recording']['kpi']=computed.team_kpi
    item['recording']['lineup'][pid]={'type':'START','slot':'start','pos':'MF'}
    item['children']['playerStats']=[{'id':pid,'data':{**computed.player_kpis[pid],'ratingBasedOn':1,
        'apx':70,'tpx':60,'fpx':50,'jmx':10,'apxGrade':'B','tpxGrade':'C','fpxGrade':'D'}}]
    evidence['player_profiles'][pid]={'name':'New','currentTeamId':'E-H'}
    evidence['player_contracts'][pid]=[{'teamId':'E-H','leagueId':'EPL','from':'2023-01-01','to':None,'no':'7','pos':'MF'}]
    result=build(evidence,mid)
    assert result['validation_passed'],result['errors']
    identity=next(d['data']['p_id'] for d in result['documents'] if d['collection']=='Player')
    assert identity<2**53
    assert next(d['data']['p_id'] for d in result['documents'] if d['collection']=='vibePlayer')==identity
    assert not any(d['collection']=='playerMST' for d in result['documents'])
    for doc in result['documents']:
        if doc['collection']=='TACTIC' and doc['data']['p_id']!='\\N':
            assert doc['data']['p_id']==str(identity)



@pytest.mark.parametrize('value,display,expected_grade',[
    (59.76,'59.7','D'),(49.99,'49.9','F'),(49.9999,'49.9','F'),
    (50.0,'50.0','D'),(59.9999,'59.9','D'),(60.0,'60.0','C')])
def test_rating_presentation_truncates_without_regrading_or_changing_raw(value,display,expected_grade):
    raw={'fpx':value,'fpxGrade':expected_grade,'jmxSeries':[value]*20}
    original=deepcopy(raw)
    result=rating_display(raw)
    assert result['fpx']==display and result['fpxGrade']==expected_grade
    assert result['jmxSeries']==[display]*20 and raw==original
    assert grade(value)==expected_grade


def test_aggregate_rating_precision_preserves_source_and_averages_before_truncation():
    items,codes,slots=aggregate_fixture()
    for index,item in enumerate(items):
        item['recording']['teamRating']['jmx']=59.79 if index<10 else 59.89
    original=deepcopy(items)
    result=build_aggregates(items,codes,slots)
    assert result['complete'],result
    assert validate_aggregate_links(result,items,codes,slots)['passed']
    assert docs(result,'sAVG')[0]['AI Rating']==59.8
    assert {d['gi_score'] for d in docs(result,'pMST')}=={59.79,59.89}
    assert docs(result,'rAVG')[0]['MH1-IDX']==59.7
    assert items==original


def test_rating_read_exposes_truncated_strings_beside_original_numbers(monkeypatch):
    from backend.api import api_match_ratings
    raw={'apx':49.9999,'apxGrade':'F','tpx':59.76,'tpxGrade':'D',
         'fpx':50.0,'fpxGrade':'D','jmx':59.76,'jmxSeries':[59.76]*20}
    recording=SimpleNamespace(teamId='H',opponentTeamId='A',kpiVersion=1,ratingBasedOn=1,kpi=None,
                              teamRating=SimpleNamespace(model_dump=lambda **kw:deepcopy(raw)))
    data=SimpleNamespace(get_recording=lambda *a:recording,
                         list_player_stats=lambda *a:{'p':{'playerId':'p',**deepcopy(raw)}})
    monkeypatch.setattr(api_match_ratings,'JpdDidData',lambda:data)
    response=api_match_ratings.read_match_rating('match','H')
    assert response.teamRating['tpx']==59.76
    assert response.teamRatingDisplay['tpx']=='59.7'
    assert response.teamRatingDisplay['apx']=='49.9'
    assert response.playerRatings[0]['jmx']==59.76
    assert response.playerRatingsDisplay[0]['jmx']=='59.7'


def test_preview_fpx_and_goals_include_own_but_ssr_excludes_it():
    evidence,mid=preview_fixture();item=evidence['source_recordings'][0]
    item['children']['records'][-1]['data']['playerId']='OWN'
    computed=calculate_kpis(source_records(item));kpi=computed.team_kpi
    item['recording']['kpi']=kpi
    item['recording']['teamRating'].update(apx=kpi['DAP']/4,tpx=kpi['DTP']/12*100,
        fpx=(min(kpi['SHOT']/15*100,99.9)+min(kpi['GOAL']/3*100,99.9))/2)
    result=build(evidence,mid)
    assert result['validation_passed'],result['errors']
    dmst=next(d['data'] for d in result['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')
    assert dmst['GOAL']==1 and dmst['OG']==1
    assert dmst['SSR']==0 and dmst['SSRScore']==0
    assert dmst['FPX']==delivery.rating_two_decimals(item['recording']['teamRating']['fpx'])
    assert dmst['GOALScore']==33.33
    wide=next(d['data'] for d in result['documents'] if d['collection']=='multiSheet_ALL' and d['data']['team_type']=='HOME')
    assert sum(v for k,v in wide.items() if k.startswith('GOAL-H'))==1
    sheet=next(d['data'] for d in result['documents'] if d['collection']=='multiSheet_GOAL' and d['data']['team_type']=='HOME')
    assert all(v==0 for k,v in sheet.items() if k.startswith('GOAL-H'))
    assert all(v==0 for k,v in wide.items() if k.startswith('SSR-H'))
    timeline=next(d['data'] for d in result['documents'] if d['collection']=='multiSheet_GOAL-시간' and d['data']['team_type']=='HOME')
    assert timeline['GOAL1']=='H1_OG_300'
    assert all(timeline[f'GOAL{n}']=='\\N' for n in range(2,11))
    assert not any(d['collection']=='playerGoal' and d['data']['team_type']=='HOME' for d in result['documents'])


def test_preview_sends_one_minute_jmx_sheet_in_footballx_columns():
    evidence,mid=preview_fixture()
    home=next(i for i in evidence['source_recordings'] if i['side']=='H')
    home['recording']['teamRating']['jmxSeries1min']=[40+i/7 for i in range(91)]+[50]
    result=build(evidence,mid)
    assert result['validation_passed'],result['errors']
    sheets={d['data']['team_type']:d for d in result['documents'] if d['collection']=='multiSheet_1m_JMX'}
    assert set(sheets)=={'HOME','AWAY'}
    data=sheets['HOME']['data']
    fields=[k for k in data if k.startswith('JMX_H')]
    assert fields==list(delivery.MINUTE_JMX_FIELDS) and len(fields)==92
    assert fields[0]=='JMX_H1_0_1' and fields[45]=='JMX_H1_45_PLUS'
    assert fields[46]=='JMX_H2_45_46' and fields[-1]=='JMX_H2_90_PLUS'
    assert data['JMX_H1_0_1']==40 and data['JMX_H1_1_2']==delivery.rating_two_decimals(40+1/7)
    assert data['JMX_H2_90_PLUS']==50
    assert {k:data[k] for k in ('gm_id','team_type')}=={'gm_id':mid,'team_type':'HOME'}
    assert not any(k.startswith('JMX-H') for k in data)


def test_preview_blocks_a_side_without_stored_one_minute_jmx():
    evidence,mid=preview_fixture()
    evidence['source_recordings'][0]['recording']['teamRating'].pop('jmxSeries1min')
    result=build(evidence,mid)
    assert not result['validation_passed']
    assert any('one-minute JMX' in error for error in result['errors'])


def run_self_tests() -> int:
    """Check mapping rules in this file without credentials or network access."""
    import unittest

    def fixture():
        return {'match_id':'m','match':{'seasonId':'20232024','round':1},
                'recording':{'halves':{'H1':{'seconds':2890},'H2':{'seconds':3000}}}}, {
                    'id':'r','data':{'half':'H2','halfSeconds':12,'act':'S','res':'GOAL','area':1,
                                    'playerId':'0000000571','posX':0,'posY':0}}

    class MappingTests(unittest.TestCase):
        def test_season_conversion(self):
            self.assertEqual(season_label('20232024'), '2023-2024')
            with self.assertRaises(ValueError):
                season_label('20232025')

        def test_new_player_id_requires_crosswalk(self):
            with self.assertRaises(ValueError):
                numeric_player_id('player-new')

        def test_decimal_player_id_is_rejected(self):
            with self.assertRaises(ValueError):
                numeric_player_id('571.0')

        def test_missing_player_id_is_rejected(self):
            with self.assertRaises(ValueError):
                numeric_player_id('\\N')

        def test_numeric_legacy_identity(self):
            self.assertEqual(numeric_player_id('0000000571'), 571)

        def test_season_specific_team_code(self):
            rows = [
                {'data': {'TCODE':'E-MU','PlSeason':None,'IDX_NAME':'OLD','Team Code':1,'No':100}},
                {'data': {'TCODE':'E-MU','PlSeason':'2025-2026','IDX_NAME':'MUNX','Team Code':16,'No':1600}},
            ]
            self.assertEqual(resolve_team_code(rows,'2025-2026','E-MU')['IDX_CODE'], 'MUNX')
            self.assertEqual(resolve_team_code(rows,'2023-2024','E-MU')['basis'], 'common-registry')

        def test_ambiguous_team_codes(self):
            rows = [{'data': {'TCODE':'E-MU','PlSeason':None,'IDX_NAME':name}} for name in ['MUNX','OTHER']]
            with self.assertRaises(ValueError):
                resolve_team_code(rows,'2025-2026','E-MU')

        def test_actual_half_duration_and_zero_coordinates(self):
            item,row = fixture()
            result = tactic_projection(item,row,'path')
            self.assertEqual(result['gr_seconds'], 2902)
            self.assertEqual(result['gr_half_seconds'], 12)
            self.assertEqual(result['p_id'], '571')
            self.assertEqual(result['gr_res_code'], 'G')
            self.assertEqual(result['gr_pos_x'], 0)
            self.assertEqual(result['gr_shoot_pos_x'], 0)
            item['recording']['legacyGiId'] = 'legacy'
            self.assertEqual(tactic_projection(item,row,'path')['gr_shoot_pos_x'], '\\N')

        def test_missing_half_duration(self):
            item,row = fixture()
            item['recording']['halves'] = {}
            with self.assertRaises(ValueError):
                tactic_projection(item,row,'path')

        def test_history_is_not_legacy_numeric_id(self):
            status,source,_ = field_rule('Player','p_id_old')
            self.assertEqual(status, 'join')
            self.assertNotEqual(source, 'players.legacyPlayerId')

        def test_raw_scores_are_not_returned_ratings(self):
            self.assertEqual(field_rule('dMST','DTP(AiTactic)')[0], 'derived')
            self.assertEqual(field_rule('dMST','DAP(AiAttack)')[0], 'derived')
            self.assertEqual(field_rule('dMST','JMX2')[1], 'recordings.teamRating.jmx')
            self.assertEqual(field_rule('dMST','DAP(AiAttack)')[1], 'recordings.kpi.DAP / 400 * 100')
            self.assertEqual(field_rule('dMST','DTP(AiTactic)')[1], 'recordings.kpi.DTP / 12 * 100')

        def test_buildup_rating_excluded_without_excluding_counts(self):
            self.assertEqual(field_rule('dMST', 'BAP(AiBuildup)')[0], 'excluded')
            self.assertEqual(field_rule('dMST', 'BAP')[0], 'candidate')
            self.assertEqual(field_rule('multiSheet_BAP', 'BAP-H1-0-5')[0], 'derived')

        def test_numeric_type_compatibility(self):
            self.assertTrue(type_compatible(1.5,['int','float']))
            self.assertFalse(type_compatible(True,['int']))
            self.assertFalse(type_compatible('1',['int']))

        def test_manager_date_is_not_match_date(self):
            self.assertNotEqual(field_rule('Manager','gm_date')[1], 'matches.date')

        def test_player_db_short_season(self):
            self.assertIn('정수', field_rule('playerDB','P-6')[1])

        def test_existing_collection_ownership(self):
            self.assertEqual(field_rule('prediction','actualWdlHome')[0], 'excluded')
            self.assertEqual(field_rule('user','uid')[0], 'out_of_scope')
            self.assertEqual(field_rule('code','Team Code')[0], 'preserve')

        def test_confirmed_manual_unused_and_season_average_rules(self):
            for field in ('Coach', 'Captain'):
                self.assertEqual(field_rule('Manager', field)[0], 'manual')
            for field in ('P-KPI40', 'P-KPI41'):
                self.assertEqual(field_rule('playerMST', field)[0], 'manual')
            for field in ('I-DAP', 'PH-DAP', 'PA-SHOT', 'PI-GOAL'):
                self.assertEqual(field_rule('pMST', field)[0], 'excluded')
            for field in ('Season', 'S_Avg', 'R_Rate'):
                self.assertEqual(field_rule('rank', field)[0], 'derived')
            self.assertEqual(field_rule('rank', 'WGR1')[0], 'derived')
            self.assertEqual(field_rule('sAVG', 'AVG')[1], '동일 시즌 sAVG.AI Rating')

        def test_x_fields_are_excluded(self):
            self.assertEqual(field_rule('dMST','X-DAP')[0], 'excluded')
            self.assertEqual(field_rule('dMST','X-SSR')[0], 'excluded')
            self.assertEqual(field_rule('dMST','DAP(AiAttack)')[0], 'derived')

        def test_unused_player_weighted_scores(self):
            for number in range(50, 69):
                self.assertEqual(field_rule('playerMST', f'P-KPI{number}')[0], 'excluded')
            self.assertEqual(field_rule('playerMST', 'P-KPI49')[0], 'candidate')

        def test_history_competition_scope(self):
            status,source,rule = field_rule('Player','p_id_old')
            self.assertEqual(status, 'join')
            self.assertIn('contracts', source)
            self.assertIn('league/cup/national/test', rule)
            self.assertEqual(field_rule('playerDB','P-17')[0], 'join')

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(MappingTests))
    return 0 if result.wasSuccessful() else 1


def test_mapping_rules():
    assert run_self_tests() == 0


def master_fixture():
    evidence, _ = preview_fixture()
    evidence.update(teams={'E-H':{'name':'Home'},'E-A':{'name':'Away'}},coach_rounds=[],coach_contracts=[])
    evidence['player_profiles']={'0000000001':{'name':'Bench','currentTeamId':'E-H','currentNo':7}}
    evidence['did_matches'].append({'id':'season-end','data':{**evidence['did_matches'][0]['data'],'date':'2024.06.30'}})
    return evidence, {'documents':[],'new_season':False,'slots':{}}


def test_master_all_includes_registered_nonparticipants_without_raw_or_ratings():
    evidence,setup=master_fixture()
    evidence['source_recordings']=[]
    evidence['player_profiles']['unrelated-foreign-profile']={}
    report=delivery.generate_masters(evidence,[],[],{},setup,'all')
    assert report['validation_passed'], report['errors']
    assert {d['collection'] for d in report['documents']}=={'Player','playerDB'}
    assert docs(report,'Player')[0]['t_code']=='E-H'
    assert not docs(report,'vibePlayer')


def test_latest_preserves_destination_only_fields_and_bound_ids():
    evidence,setup=master_fixture()
    original=delivery.generate_masters(evidence,[],[],{},setup,'all')
    for doc in original['documents']:
        evidence['target_existing'].setdefault(doc['collection'],[]).append(
            {'id':'existing-'+doc['collection'],'data':{**doc['data'],'uid':'manual-uid','manualNote':'keep'}})
    unchanged=delivery.generate_masters(evidence,[],[],{},setup,'latest')
    assert unchanged['validation_passed'], unchanged['errors']
    assert len(unchanged['documents'])==0
    evidence['player_profiles']['0000000001']['name']='Renamed'
    changed=delivery.generate_masters(evidence,[],[],{},setup,'latest')
    assert changed['validation_passed'], changed['errors']
    assert len(changed['documents'])==2
    for doc in changed['documents']:
        assert doc['document_id']=='existing-'+doc['collection']
        assert doc['data']['uid']=='manual-uid'
        assert doc['data']['manualNote']=='keep'
        merged=delivery.decide_merge(doc,evidence['target_existing'][doc['collection']][0]['data'])
        assert merged


def test_latest_transfer_uses_season_end_and_clears_optional_contract_fields():
    evidence,setup=master_fixture()
    evidence['player_contracts']={'0000000001':[
        {'teamId':'E-H','from':'2023.07.01','to':'2024.01.01','no':7},
        {'teamId':'E-A','from':'2024.01.01','to':None,'no':None,'pos':None}]}
    report=delivery.generate_masters(evidence,[],[],{},setup,'latest')
    assert report['validation_passed'], report['errors']
    player=docs(report,'Player')[0]
    assert player['t_code']=='E-A' and player['pt_end']=='9999.99.99'
    assert player['pt_num'] is None and player['pt_pos'] is None
    assert docs(report,'playerDB')[0]['P-7']=='E-A'


def test_master_manager_switch_uses_scheduled_fixture_without_raw():
    evidence,setup=master_fixture()
    evidence['player_profiles']={}
    first=evidence['did_matches'][0]
    second={'id':'next-game','data':{**first['data'],'date':'2024.02.01','round':2}}
    def contract(team,coach,start,end=None):
        return {'data':{'teamId':team,'coachId':coach,'coachName':coach,'coachNameEn':coach,
                        'from':start,'to':end,'status':'MANAGER'}}
    evidence['coach_contracts']=[contract('E-H','old','2023.07.01','2024.01.01'),
        contract('E-H','new','2024.01.02'),contract('E-A','away','2023.07.01')]
    report=delivery.generate_masters(evidence,[first,second],[],{},setup,'all')
    assert report['validation_passed'], report['errors']
    home=sorted((d for d in docs(report,'Manager') if d['T_Code']=='E-H'),key=lambda d:d['Round'])
    assert len(home)==2 and home[0]['e_date']=='2024.01.01'
    assert home[1]['Manager_EN']=='new' and home[1]['e_date']=='9999.99.99'
    assert home[0]['m_id']!=home[1]['m_id']


def test_active_coach_without_round_context_is_reported_instead_of_silently_omitted():
    evidence,setup=master_fixture()
    evidence['coach_contracts']=[{'data':{'teamId':'E-H','coachId':'new-coach','from':'2024.01.01','to':None}}]
    report=delivery.generate_masters(evidence,[],[],{},setup,'latest')
    assert not report['validation_passed']
    assert any('round mapping' in error for error in report['errors'])


def test_master_partial_source_cannot_overwrite_existing_season_aggregates():
    evidence,setup=master_fixture()
    evidence['target_existing']['dMST']=[{'id':'missing','data':{'gm_round':38,'t_code':'E-A'}}]
    report=delivery.generate_masters(evidence,[],[],{},setup,'all')
    assert report['validation_passed'],report['errors']
    assert report['aggregate_status']=='blocked' and report['blocked_groups']==['aggregates']
    assert any('coverage incomplete' in e for e in report['warnings'])
    assert {d['collection'] for d in report['documents']}=={'Player','playerDB'}


def test_match_scope_excludes_masters_managers_and_aggregates(monkeypatch):
    evidence,mid=preview_fixture()
    # Complete the rating snapshot required by production validation.
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F',tpxGrade='F',fpxGrade='F')
    evidence['coach_rounds']=[{'data':{'teamId':'E-H','round':1,'plSeason':'2023-2024','coachId':'missing'}}]
    def forbidden(*args,**kwargs): raise AssertionError('match mode must not generate season aggregates')
    monkeypatch.setattr(delivery,'build_aggregates',forbidden)
    report=delivery.generate_delivery(evidence,evidence['did_matches'],[],{},
        {'documents':[],'new_season':False},match_only=True)
    assert report['validation_passed'], (report['errors'],[c for c in report['checks'] if not c['passed']])
    assert report['documents']
    assert all(d['collection'] in delivery.MATCH_COLLECTIONS for d in report['documents'])
    assert not {d['collection'] for d in report['documents']}&delivery.MASTER_COLLECTIONS


@pytest.mark.parametrize('mode',['all','latest'])
def test_nonmatch_scope_is_season_only_and_never_split_by_round(mode):
    scope={'seasonId':'20232024','mode':mode}
    source=object.__new__(delivery.SourceCapture)
    assert source.split_scopes(scope)==[scope]
    for field in ('roundFrom','roundTo','matchId'):
        with pytest.raises(BackendError,match='season only'):
            delivery.delivery_mode({**scope,field:1})


def test_all_posts_queue_work_before_source_or_writer_is_created(service,monkeypatch):
    svc,_,_,calls=service
    submitted=[]
    svc.pool=SimpleNamespace(submit=lambda *args:submitted.append(args))
    svc.source_factory=lambda:pytest.fail('request handler performed source reads')
    svc.writer_factory=lambda:pytest.fail('request handler constructed a Firestore writer')
    monkeypatch.setattr(api_aifootballx,'delivery_service',lambda:svc)
    app=FastAPI()
    app.include_router(api_aifootballx.router,prefix='/api/v1')
    app.dependency_overrides[api_aifootballx.delivery_operator]=lambda:CurrentUser(uid='operator',claims={})
    client=TestClient(app)
    for path in ('send/matches','send/masters','send/aggregates','send/all'):
        response=client.post('/api/v1/aifootballx/'+path,data={'season':'2023-2024','latest':'true'})
        assert response.status_code==202
        assert response.json()['status']=='queued'
        assert response.json()['scope']['latest'] is True
    assert len(submitted)==4 and not calls
    for removed in ('preview', 'send/latest'):
        assert client.post('/api/v1/aifootballx/'+removed,data={'season':'2023-2024'}).status_code == 404
    schema=app.openapi()
    for mode in ('matches','masters','aggregates','all'):
        body=schema['paths']['/api/v1/aifootballx/send/'+mode]['post']['requestBody']['content']['application/x-www-form-urlencoded']['schema']
        form=schema['components']['schemas'][body['$ref'].split('/')[-1]]
        assert form['required']==['season']
        assert form['properties']['latest']['type']=='boolean'
        assert form['properties']['latest']['default'] is False
        if mode=='masters': assert set(form['properties'])=={'season','latest'}


def test_latest_no_changes_completes_without_writer(service):
    svc,source,_,calls=service
    def capture(*args):
        return delivery.finish_delivery([],[],[],{},'latest'),{'documents':{},'queries':[]}
    source.capture=capture
    svc.writer_factory=lambda:pytest.fail('unchanged latest must not construct a writer')
    ident=svc.send_scope({'seasonId':'20232024','mode':'latest'},'operator')
    assert svc.store.job(ident,'operator')['state']=='complete'
    assert svc.public_status('operator')['mode']=='latest'
    assert not calls


def test_contract_group_guard_detects_changes_by_full_path():
    source=object.__new__(delivery.SourceCapture)
    def snap(path,version):
        return SimpleNamespace(id='shared-id',reference=SimpleNamespace(path=path),exists=True,
                               update_time=SimpleNamespace(isoformat=lambda:version))
    snapshots=[snap('players/a/contracts/shared-id','one'),snap('players/b/contracts/shared-id','two')]
    query=SimpleNamespace(limit=lambda n:SimpleNamespace(stream=lambda **kwargs:snapshots))
    source.did=SimpleNamespace(collection_group=lambda name:query)
    guards={'documents':{},'queries':[{'group':'contracts','bound':10,
            'versions':{s.reference.path:source.version(s) for s in snapshots}}]}
    source.assert_fresh(guards)
    snapshots.pop()
    with pytest.raises(BackendError) as changed: source.assert_fresh(guards)
    assert changed.value.code=='aifootballx_source_changed'


def test_send_enabled_by_default():
    from backend.system.system_firestore import Settings
    assert Settings.model_fields['aifootballx_write_enabled'].default is True


@pytest.mark.parametrize('bad_slot',[False,True])
@pytest.mark.parametrize('with_fixtures',[False,True])
@pytest.mark.parametrize('mode', ['latest', 'masters'])
def test_master_capture_reads_registration_without_match_children(monkeypatch,tmp_path,bad_slot,with_fixtures,mode):
    evidence,_=master_fixture()
    source=object.__new__(delivery.SourceCapture)
    source.documents={};source.queries=[]
    empty=SimpleNamespace(limit=lambda n:SimpleNamespace(stream=lambda **kwargs:[]))
    source.did=SimpleNamespace(collection_group=lambda name:SimpleNamespace(where=lambda **kwargs:empty),
        document=lambda path:SimpleNamespace(path=path),
        get_all=lambda refs,**kwargs:[SimpleNamespace(reference=ref,exists=False,to_dict=lambda:None) for ref in refs])
    source.target=object()
    paths=[]
    def rows(client,path,filters=(),**kwargs):
        paths.append(path)
        assert not any(part in path for part in ('/records','/paths','/playerStats','/cards'))
        if path in ('players','coachContracts'):
            assert filters and filters[0][0] in ('currentTeamId','teamId')
        if client is source.target and path in ('Player','playerDB'):
            assert filters and filters[0][0] in ('PlSeason','`P-6`','P-6')
        if client is source.did:
            if path=='matches' and with_fixtures: return evidence['did_matches']
            if path=='players': return [{'id':k,'data':v} for k,v in evidence['player_profiles'].items()]
            if path=='teams': return [{'id':k,'data':{**v,'currentLeagueId':'EPL'}} for k,v in evidence['teams'].items()]
            if path=='coachContracts' and with_fixtures:
                return [{'id':tid,'data':{'teamId':tid,'coachId':tid,'coachName':tid,'coachNameEn':tid,
                    'from':'2023.07.01','to':None,'status':'MANAGER'}} for tid in evidence['teams']]
        if client is source.target and path=='code':
            return [{'id':str(n),**r} for n,r in enumerate(evidence['ai_samples']['code'])]
        return []
    source.rows=rows
    source.get=lambda path:{}
    source.get_many=lambda paths:{p:evidence['teams'][p.split('/')[-1]] for p in paths if p.startswith('teams/')}
    source.assert_fresh=lambda guards:None
    capture_progress = []
    source.set_progress_callback(capture_progress.append)
    slot_path=tmp_path/'bad-slots.json' if bad_slot else None
    if slot_path: slot_path.write_text('{',encoding='utf-8')
    if mode == 'masters':
        source.did.get_all = lambda *args, **kwargs: pytest.fail('Masters must not read recording heads')
    report,guards=source.capture({'seasonId':'20232024','mode':mode},slot_path)
    assert report['validation_passed'],report['errors']
    assert len(report['documents'])==(4 if with_fixtures else 2)
    assert capture_progress == sorted(capture_progress)
    assert capture_progress[0] == 0 and capture_progress[-1] == 100
    assert any(20 < value <= 65 for value in capture_progress)
    assert guards['queries'][0]['group']=='contracts'
    assert 'coachContracts' in paths and 'coaches' not in paths
    assert ('coachRounds' in paths) is (not with_fixtures)
    if mode == 'masters':
        assert report['aggregate_status'] is None and not report['warnings']
    elif bad_slot:
        assert report['aggregate_status']=='blocked' and report['warnings']
        assert 'slot_file' not in guards


def test_master_all_generates_all_six_aggregates_without_match_detail():
    items,codes,slots=aggregate_fixture()
    fixtures=[{'id':i['match_id'],'data':i['match']} for i in items if i['side']=='H']
    contracts=[{'data':{'teamId':r['data']['TCODE'],'coachId':str(n),'coachName':'감독'+str(n),
                'coachNameEn':'Coach '+str(n),'from':'2024.07.01','to':None,'status':'MANAGER'}}
               for n,r in enumerate(codes,1)]
    evidence={'did_matches':fixtures,'ai_samples':{'code':codes},'target_existing':{},'player_profiles':{},
              'teams':{},'coach_contracts':contracts}
    report=delivery.generate_masters(evidence,fixtures,items,slots,
        {'documents':[],'new_season':False},'all')
    assert report['validation_passed'],report['errors']
    collections={d['collection'] for d in report['documents']}
    assert set(delivery.AGGREGATES)<=collections
    assert not collections&delivery.MATCH_COLLECTIONS
    assert report['aggregate_validation']['passed']


def test_match_new_season_can_send_without_nonmatch_setup():
    evidence,_=preview_fixture()
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F',tpxGrade='F',fpxGrade='F')
    report=delivery.generate_delivery(evidence,evidence['did_matches'],[],{},
        {'documents':[{'collection':'code','document_id':'season-code','data':{'PlSeason':'2023-2024'}}],
         'new_season':True},match_only=True)
    assert report['validation_passed'],report['errors']
    assert report['documents']
    assert all(doc['collection'] in delivery.MATCH_COLLECTIONS for doc in report['documents'])


def test_match_capture_does_not_require_season_code_or_slot_setup(monkeypatch,tmp_path):
    evidence,_=preview_fixture()
    incomplete = deepcopy(evidence['did_matches'][0])
    incomplete['id'] = 'unfinished-match'
    evidence['did_matches'].append(incomplete)
    existing_targets = {}
    source=object.__new__(delivery.SourceCapture)
    source.did=object();source.target=SimpleNamespace(collection=lambda col:SimpleNamespace(
        limit=lambda n:SimpleNamespace(stream=lambda **kwargs:[])))
    source.documents={};source.queries=[]
    recordings={f'matches/{i["match_id"]}/recordings/{i["side"]}':i for i in evidence['source_recordings']}
    class Did:
        def document(self,path): return SimpleNamespace(path=path)
        def get_all(self,refs,**kwargs):
            return [SimpleNamespace(reference=ref,exists=ref.path in recordings,
                    update_time=SimpleNamespace(isoformat=lambda:'version'),
                    to_dict=lambda p=ref.path:recordings[p]['recording']) for ref in refs]
    source.did=Did()
    def rows(client,path,filters=(),**kwargs):
        if client is source.did:
            if path=='matches': return evidence['did_matches']
            parent,_,child=path.rpartition('/')
            if parent in recordings: return recordings[parent]['children'].get(child,[])
        if client is source.target and path=='code':
            return [{'id':str(n),**row} for n,row in enumerate(evidence['ai_samples']['code'])]
        if client is source.target:
            return existing_targets.get(path, [])
        return []
    source.rows=rows;source.get=lambda path:{};source.assert_fresh=lambda guards:None
    monkeypatch.setattr(delivery,'plan_new_season',lambda *a,**k:pytest.fail('Match delivery attempted season setup'))
    for item in evidence['source_recordings']:
        item['recording']['teamRating'].update(apxGrade='F',tpxGrade='F',fpxGrade='F')
    report,guards=source.capture({'seasonId':'20232024','mode':'matches','roundFrom':1,'roundTo':1},
                                tmp_path/'missing-aggregate-slots.json')
    assert report['validation_passed'],report['errors']
    assert report['skippedMatches'] == [
        {'gmId': 'unfinished-match', 'round': 1, 'reason': 'recording_not_final', 'incompleteSides': ['H', 'A'],
         'incompleteTeamIds': [incomplete['data']['homeTeamId'], incomplete['data']['awayTeamId']]},
    ]
    assert report['summary']['matches'] == 1
    assert 'slot_file' not in guards and guards['new_code']=={}
    for doc in report['documents']:
        existing_targets.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': doc['data']})
    scope = {'seasonId':'20232024','mode':'matches','roundFrom':1,'roundTo':1,'latest':True}
    unchanged, _ = source.capture(scope, None)
    assert unchanged['validation_passed'], unchanged['errors']
    assert not unchanged['documents'] and unchanged['summary']['unchangedDocuments'] > 0
    extra = deepcopy(existing_targets['TACTIC'][0])
    extra['id'] = 'obsolete-event'
    extra['data']['gr_half_seconds'] += 1
    existing_targets['TACTIC'].append(extra)
    rejected, _ = source.capture(scope, None)
    assert not rejected['validation_passed']
    assert any('unmatched target documents' in e for e in rejected['errors'])


def test_match_first_then_all_can_create_missing_season_code_and_slots():
    items,codes,_=aggregate_fixture()
    fixtures=[{'id':i['match_id'],'data':i['match']} for i in items if i['side']=='H']
    for row in codes: row['data']['PlSeason']=None
    original=plan_new_season('2024-2025',fixtures,codes,{}, {'seasonSlotMappings':{}})
    after_matches=plan_new_season('2024-2025',fixtures,codes,
        {'dMST':[{'id':'match-already-sent'}]}, {'seasonSlotMappings':{}})
    assert after_matches==original
    assert len(after_matches['documents'])==20
    after_matches['slots'] = deepcopy(aggregate_fixture()[2])
    contracts=[{'data':{'teamId':r['data']['TCODE'],'coachId':str(n),'coachName':'Coach '+str(n),
        'coachNameEn':'Coach '+str(n),'from':'2024.07.01','to':None,'status':'MANAGER'}} for n,r in enumerate(codes,1)]
    evidence={'did_matches':fixtures,'ai_samples':{'code':codes+after_matches['code_rows']},
        'target_existing':{'dMST':[{'id':'already-sent','data':{'gm_round':1,'t_code':'T01'}}]},
        'player_profiles':{},'teams':{},'coach_contracts':contracts}
    after_matches['slots']['seasonSlotMappings']['2024-2025']['rankSlotToCodeTeamCodeMapping'] = (
        aggregate_fixture()[2]['seasonSlotMappings']['2024-2025']['rankSlotToCodeTeamCodeMapping'])
    report=delivery.generate_masters(evidence,fixtures,items,after_matches['slots'],after_matches,'all')
    assert report['validation_passed'],report['errors']
    assert report['aggregate_status']=='ready' and not report['warnings']
    assert len(docs(report,'code'))==20
    assert set(delivery.AGGREGATES)<={d['collection'] for d in report['documents']}


def test_new_season_setup_preserves_existing_explicit_slot_order():
    items,codes,_=aggregate_fixture()
    fixtures=[{'id':i['match_id'],'data':i['match']} for i in items if i['side']=='H']
    for row in codes: row['data']['PlSeason']=None
    slots={'seasonSlotMappings':{'2024-2025':{'cavgSlotToCodeTeamCodeMapping':{
        str(n):{'codeTeamCode':21-n} for n in range(1,21)}}}}
    setup=plan_new_season('2024-2025',fixtures,codes,{'dMST':[{'id':'match'}]},slots)
    assert setup['slots']==slots and len(setup['documents'])==20
    assert all('DID_CAVG_SLOT' not in d['data'] for d in setup['documents'])


@pytest.mark.parametrize('mode',['all','latest'])
def test_invalid_season_rating_blocks_only_aggregates_not_player_master(mode):
    evidence,setup=master_fixture()
    items,codes,slots=aggregate_fixture()
    evidence['ai_samples']['code']+=codes
    items[0]['recording']['ratingBasedOn']=999
    report=delivery.generate_masters(evidence,[],items,slots,setup,mode)
    assert report['validation_passed'],report['errors']
    assert report['aggregate_status']=='blocked' and report['warnings']
    assert {d['collection'] for d in report['documents']}=={'Player','playerDB'}
    assert not {d['collection'] for d in report['documents']}&set(delivery.AGGREGATES)


def test_aggregate_builder_failure_is_reported_without_losing_master_candidates(monkeypatch):
    evidence,setup=master_fixture()
    items,_,_=aggregate_fixture()
    def broken(*args,**kwargs): raise ValueError('bad aggregate source')
    monkeypatch.setattr(delivery,'build_aggregates',broken)
    report=delivery.generate_masters(evidence,[],items,{},setup,'latest')
    assert report['validation_passed'] and report['aggregate_status']=='blocked'
    assert len(report['documents'])==2 and report['warnings']


def test_master_transmission_completes_even_when_aggregate_group_is_blocked(service):
    svc,source,_,calls=service
    def capture(scope,*args):
        evidence,setup=master_fixture()
        evidence['target_existing']['dMST']=[{'id':'missing','data':{'gm_round':38,'t_code':'E-A'}}]
        report=delivery.generate_masters(evidence,[],[],{},setup,scope['mode'])
        return report,{'documents':{},'queries':[]}
    source.capture=capture
    svc.send_scope({'seasonId':'20232024','mode':'latest'},'operator')
    status=svc.public_status('operator')
    assert len(calls)==2 and status['counts']=={'success':2}
    assert status['validationPassed'] is True
    assert status['status']=='fail' and status['blockedGroups']==['aggregates']
    assert status['aggregateStatus']=='blocked' and 'coverage incomplete' in status['reason']
    assert status['warnings'] and not status['failures']


def test_invalid_master_still_prevents_delivery_despite_independent_aggregates(service):
    svc,source,_,calls=service
    def capture(scope,*args):
        evidence,setup=master_fixture()
        evidence['player_profiles']['0000000001']['name']=None
        return delivery.generate_masters(evidence,[],[],{},setup,scope['mode']),{'documents':{},'queries':[]}
    source.capture=capture
    svc.send_scope({'seasonId':'20232024','mode':'latest'},'operator')
    assert svc.public_status('operator')['validationPassed'] is False
    assert not calls


def test_season_scoped_contract_guard_ignores_unrelated_history_and_detects_new_registration():
    source=object.__new__(delivery.SourceCapture)
    def snap(pid,start,end,version):
        return SimpleNamespace(id=pid,reference=SimpleNamespace(path=f'players/{pid}/contracts/c'),exists=True,
            update_time=SimpleNamespace(isoformat=lambda:version),
            to_dict=lambda:{'teamId':'T01','from':start,'to':end})
    snapshots=[snap('relevant','2024.07.01',None,'v1'),snap('old','2000.07.01','2001.06.30','v1')]
    filters=[]
    class Query:
        def where(self,**kwargs): filters.append(kwargs['filter']);return self
        def select(self,fields): assert fields==['from','to'];return self
        def limit(self,n): return self
        def stream(self,**kwargs): return snapshots
    source.did=SimpleNamespace(collection_group=lambda group:Query())
    guard={'group':'contracts','filters':[('teamId','in',['T01'])],'bound':50,
           'season_range':['20240701','20250630'],'membership_only':True}
    guard['versions']=source.guard_versions(snapshots,guard)
    assert set(guard['versions'])=={'players/relevant/contracts/c'}
    snapshots[1]=snap('old','2000.07.01','2001.06.30','v2')
    source.assert_fresh({'documents':{},'queries':[guard]})
    assert filters[0].field_path=='teamId' and filters[0].value==['T01']
    snapshots.append(snap('new','2024.08.01',None,'v1'))
    with pytest.raises(BackendError) as changed: source.assert_fresh({'documents':{},'queries':[guard]})
    assert changed.value.code=='aifootballx_source_changed'


def test_code_guard_ignores_other_season_but_rejects_relevant_mapping_changes():
    source=object.__new__(delivery.SourceCapture)
    code=[{'id':'global','data':{'TCODE':'T01','IDX_NAME':'ONE'}},
          {'id':'other-season','data':{'TCODE':'T01','PlSeason':'2030-2031','IDX_NAME':'FUTURE'}}]
    scope={'season':'2024-2025','teams':['T01']}
    guard={'documents':{},'queries':[],'code_scope':scope,'reference_code':delivery.code_reference(code,scope)}
    source.target=object();source.rows=lambda *args,**kwargs:code
    code[1]['data']['IDX_NAME']='FUTURE-CHANGED'
    source.assert_fresh(guard)
    code[0]['data']={**code[0]['data'],'IDX_NAME':'CHANGED'}
    with pytest.raises(BackendError) as changed: source.assert_fresh(guard)
    assert changed.value.code=='aifootballx_source_changed'


def test_unchanged_latest_checks_source_once_and_never_creates_writer(service):
    svc,source,_,calls=service
    validations=[]
    source.assert_fresh=lambda guards:validations.append(guards)
    source.capture=lambda *args:(delivery.finish_delivery([],[],[],{},'latest'),{'documents':{},'queries':[]})
    svc.writer_factory=lambda:pytest.fail('No changed documents')
    svc.send_scope({'seasonId':'20232024','mode':'latest'},'operator')
    assert len(validations)==1 and not calls


def test_retry_checks_source_once_and_reuses_failed_document_only(service):
    svc,source,writer,calls=service
    validations=[]
    source.assert_fresh=lambda guards:validations.append(guards)
    scope={'seasonId':'20232024','mode':'matches'}
    svc.send_scope(scope,'operator')
    assert len(validations)==2 and calls==['one','two']
    writer.fail_two=False
    validations.clear()
    svc.send_scope(scope,'operator')
    assert validations==[{'documents':{},'queries':[]}]
    assert calls==['one','two','two'] and svc.public_status('operator')['status']=='complete'


def chelsea_fpx_waiver_fixture():
    evidence,_=preview_fixture()
    mid='20232024eplj2rgn13na28rd2b8q0009'
    match=evidence['did_matches'][0]
    match['id']=mid
    match['data'].update(homeTeamId='E-CH',awayTeamId='E-LI')
    for item in evidence['source_recordings']:
        item['match_id']=mid;item['match']=deepcopy(match['data'])
        item['recording']['teamId']='E-CH' if item['side']=='H' else 'E-LI'
        if item['side']=='H':
            item['children']['records'] += [{'id':f'miss-{n}','data':{'half':'H1','halfSeconds':400+n*10,
                'seq':3+n,'act':'S','res':'R','area':2,'posX':0,'posY':100}} for n in range(9)]
            kpi=calculate_kpis(source_records(item)).team_kpi
            item['recording']['kpi']=kpi
            item['recording']['teamRating'].update(apx=kpi['DAP']/4,tpx=kpi['DTP']/12*100,fpx=50.0,fpxGrade='F')
    for row,team in zip(evidence['ai_samples']['code'],('E-CH','E-LI'),strict=True): row['data']['TCODE']=team
    return evidence,mid


def test_approved_chelsea_fpx_snapshot_can_be_delivered_with_auditable_exception():
    evidence,mid=chelsea_fpx_waiver_fixture()
    report=build_preview(evidence,mid,covers=JpdDidData._contract_covers_match_date,match_only=True)
    assert report['validation_passed'],(report['errors'],[c for c in report['checks'] if not c['passed']])
    waived=[c for c in report['checks'] if c.get('waived')]
    assert len(waived)==1 and waived[0]['name']=='H:source-FPX-grade'
    assert waived[0]['actual_passed'] is False and waived[0]['stored']=='F' and waived[0]['expected']=='D'
    assert evidence['source_recordings'][0]['recording']['teamRating']['fpxGrade']=='F'
    strict=build_preview(evidence,mid,covers=JpdDidData._contract_covers_match_date)
    assert not strict['validation_passed']


@pytest.mark.parametrize('change',['match','team','opponent','score','grade'])
def test_chelsea_fpx_exception_does_not_disable_other_rating_validation(change):
    evidence,mid=chelsea_fpx_waiver_fixture()
    home=evidence['source_recordings'][0]
    if change=='match':
        mid='20232024eplj2rgn13na28rd2b8q0010'
        evidence['did_matches'][0]['id']=mid
        for item in evidence['source_recordings']: item['match_id']=mid
    if change=='team': home['recording']['teamId']='E-LI'
    if change=='opponent': home['match']['awayTeamId']='E-H'
    if change=='score': home['recording']['teamRating']['fpx']=50.1
    if change=='grade': home['recording']['teamRating']['fpxGrade']='C'
    report=build_preview(evidence,mid,covers=JpdDidData._contract_covers_match_date,match_only=True)
    assert not report['validation_passed']
    assert not any(c.get('waived') for c in report['checks'])


# Delivery policy regressions (offline; no service clients).




@pytest.mark.parametrize('match_side,signature', list(APPROVED_RAW_EXCLUSIONS.items()))
def test_reviewed_raw_exclusion_is_exact_and_never_deletes_source(match_side, signature):
    ident, player, half, seconds, act, res = signature
    event = KpiRecord(ident, half, seconds, 0, act, res, 6, player_id=player, legacy_flags={'tap': True})
    other = KpiRecord('unreviewed', half, seconds, 1, act, res, 6, player_id=player, legacy_flags={'tap': True})
    records = [event, other]
    assert reviewed_records(*match_side, records) == [other]
    assert records == [event, other]
    assert reviewed_records('another-match', match_side[1], records) == records
    from dataclasses import replace
    with pytest.raises(ValueError, match='exclusion changed'):
        reviewed_records(*match_side, [replace(event, seconds=seconds + 1)])


def test_reviewed_orphan_path_delta_does_not_waive_other_mismatches():
    match = '20242025eplj2rgn13na28rd2b8q0070'
    assert approved_path_difference(match, 'H', 'DTP', 21, 16)
    assert approved_path_difference(match, 'H', 'TTP', 69, 58)
    assert not approved_path_difference(match, 'H', 'DTP', 22, 16)
    assert not approved_path_difference(match, 'A', 'DTP', 21, 16)
    assert not approved_path_difference(match, 'H', 'SHOT', 21, 16)


def test_ssr_index_is_uncapped_and_keeps_operating_precision_without_changing_fpx():
    evidence, mid = preview_fixture()
    result = build(evidence, mid)
    home = next(d['data'] for d in result['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')
    raw = calculate_kpis(delivery.source_records(evidence['source_recordings'][0])).team_kpi
    assert home['SSRScore'] == delivery.rounded(raw['SSR'] / .18 * 100, 2)
    assert home['SSRScore'] > 99.9
    assert home['FPX'] == rating_two_decimals(evidence['source_recordings'][0]['recording']['teamRating']['fpx'])
    assert home['SSR(AiSSR)'] == delivery.rounded(raw['SSR'] / .18 * 100, 1)


def test_decimal_mean_prevents_one_hundredth_loss_before_truncation():
    assert delivery.precise_mean([99.9, 95.0, 35.05]) == 76.65
    assert rating_two_decimals(delivery.precise_mean([99.9,95.0,35.05])) == 76.65


def test_existing_registration_alias_is_preserved_verbatim_by_contract_identity():
    evidence, setup = master_fixture()
    contract = {'teamId':'E-H','leagueId':'EPL','from':'2023.01.01','no':7}
    evidence['player_contracts'] = {'0000000001':[contract]}
    old = {'PlSeason':'2023-2024','p_id':1,'l_code':'EPL','t_code':'E-H',
           'pt_begin':'2023.01.01','p_id_old':'E-EV07,E-CA34.E-HU60'}
    evidence['target_existing']['Player']=[{'id':'old','data':old}]
    assert delivery.registration_alias(evidence,'0000000001','2023-2024',contract) == old['p_id_old']
    assert delivery.registration_alias(evidence,'0000000001','2023-2024',dict(contract,from_='unused',teamId='E-A')) == ''


def test_player_names_remove_whitespace_and_literal_line_endings_only():
    for value in ('Demarai Gray\r\n',' Demarai Gray ','Demarai Gray\\r\\n'):
        assert delivery.clean_player_name(value) == 'Demarai Gray'
    assert delivery.clean_player_name('Name\\nInside') == 'Name\\nInside'


def test_club_labels_keep_operating_spelling_except_explicit_user_corrections():
    old={'t_code':'E-NF','t_Nm':'노팅엄 포레스트'}
    assert delivery.delivery_payload('dMST',dict(old,t_Nm='노팅엄 포리스트'),old)['t_Nm']==old['t_Nm']
    for team,name in [('E-EV','에버턴'),('E-LE','레스터')]:
        old={'t_code':team,'t_Nm':'old-label'}
        assert delivery.delivery_payload('dMST',dict(old),old)['t_Nm']==name
    assert delivery.delivery_payload('dMST',{'t_code':'OTHER','t_Nm':'new-label'},old)['t_Nm']=='new-label'


def test_rate_precision_preserves_only_equivalent_ieee_values_not_real_changes():
    original={'SSR':.33299999999999996}
    assert delivery.delivery_payload('pMST',{'SSR':1/3},original)['SSR']==original['SSR']
    assert delivery.delivery_payload('pMST',{'SSR':.334},original)['SSR']==.334
    assert delivery.delivery_payload('mMST',{'H-ASR':1/3})['H-ASR']==.333333
    assert delivery.delivery_payload('mMST',{'6H-SSR':1/3})['6H-SSR']==.333


def test_existing_relegated_club_registration_uses_latest_did_contract_and_real_kit():
    evidence, setup = master_fixture()
    evidence['player_profiles']['0000000001']['currentTeamId']='E-OUT'
    evidence['player_contracts']={'0000000001':[
        {'teamId':'E-H','leagueId':'EPL','from':'2020.07.23','to':'2020.07.29','no':0},
        {'teamId':'E-OUT','leagueId':'EPL','from':'2020.09.01','to':'2024.08.31','no':10},
        {'teamId':'E-OUT','leagueId':'EPL','from':'2024.05.31','to':'2024.08.31','no':0}]}
    evidence['target_existing']['playerDB']=[{'id':'old','data':{'P-1':1,'P-6':2324,'P-7':'E-OUT'}}]
    link=delivery.registration_link(evidence,'0000000001','2023-2024',evidence['did_matches'])
    assert link['teamId']=='E-OUT' and link['from']=='2024.05.31' and link['no']==10


def test_imported_aggregate_totals_use_raw_and_modern_drift_is_rejected():
    evidence, mid = preview_fixture()
    mid='20242025eplj2rgn13na28rd2b8q0070'
    source=evidence['source_recordings'][0]
    source['match_id']=mid
    source['recording']['legacyGiId']='legacy'
    for row in source['children']['records']:
        row['data'].update(legacyKpiFlags={'tap': True, 'dap': True},
                           legacyPathId=row['id'], legacyPathType='UPP', legacyPathTtp=False)
    # Fixture records carry legacy flags, so the approved stored path delta is auditable.
    computed=calculate_kpis(delivery.source_records(source)).team_kpi
    source['recording']['kpi']={**computed,'DTP':computed['DTP']+5,'TTP':computed['TTP']+11}
    items=[{'match_id':mid,'side':'H','match':source['match'],'recording':source['recording']}]
    original=deepcopy(items)
    corrected=delivery.reviewed_aggregate_items(evidence,items)
    assert corrected[0]['recording']['kpi']['DTP']==computed['DTP']
    assert corrected[0]['recording']['kpi']['TTP']==computed['TTP']
    assert items==original
    source['recording']['kpi']['SHOT']+=1
    corrected=delivery.reviewed_aggregate_items(evidence,items)
    assert corrected[0]['recording']['kpi']['SHOT']==computed['SHOT']
    source['recording'].pop('legacyGiId')
    with pytest.raises(ValueError,match='Unreviewed aggregate KPI'):
        delivery.reviewed_aggregate_items(evidence,items)


def test_aggregate_capture_reads_all_imported_raw_with_guards_without_match_allowlist():
    capture=object.__new__(delivery.SourceCapture)
    capture.did=object()
    calls=[]
    def rows(client,path,filters=(),**kwargs):
        calls.append((path,filters,kwargs))
        return []
    capture.rows=rows
    evidence={'source_recordings':[]}
    mid='arbitrary-imported-match'
    capture.capture_aggregate_review_sources(evidence,[
        {'match_id':'new-match','side':'H','recording':{},'match':{}},
        {'match_id':mid,'side':'H','recording':{'legacyGiId':'legacy'},'match':{}}])
    assert len(calls)==1 and all(c[2]['source'] for c in calls)
    assert all(mid in c[0] for c in calls)
    assert calls[0][1]==()
    assert evidence['source_recordings'][0]['match_id']==mid
    capture.capture_aggregate_review_sources(evidence,[
        {'match_id':mid,'side':'H','recording':{'legacyGiId':'legacy'},'match':{}}])
    assert len(calls)==1  # Already captured RAW is not read again.


def test_streamed_aggregate_review_releases_raw_between_teams_and_matches_eager_results():
    import weakref

    class RawRows(list):
        pass

    evidence, _ = preview_fixture()
    template = evidence['source_recordings'][0]
    template['recording']['legacyGiId'] = 'imported'
    items = [{**template, 'match_id': f'imported-{n}', 'children': None} for n in range(80)]
    eager = [{**item, 'children': deepcopy(template['children'])} for item in items]
    expected = delivery.reviewed_aggregate_items({'source_recordings': eager}, items)
    refs, calls = [], []

    def load(item):
        assert all(ref() is None for ref in refs), 'Previous team RAW is still retained'
        rows = RawRows(deepcopy(template['children']['records']))
        refs.append(weakref.ref(rows))
        calls.append(item['match_id'])
        return {**item, 'children': {'records': rows}}

    actual = delivery.reviewed_aggregate_items({'source_recordings': []}, items, source_loader=load)
    assert actual == expected
    assert len(calls) == 80 and all(ref() is None for ref in refs)


@pytest.mark.parametrize('empty', [False, True])
def test_streamed_aggregate_review_keeps_missing_and_empty_raw_validation(empty):
    evidence, _ = preview_fixture()
    item = evidence['source_recordings'][0]
    item['recording']['legacyGiId'] = 'imported'
    loader = (lambda item: {**item, 'children': {'records': []}}) if empty else (lambda item: None)
    with pytest.raises(ValueError, match='empty' if empty else 'missing'):
        delivery.reviewed_aggregate_items({'source_recordings': []}, [item], source_loader=loader)


def test_streamed_aggregate_documents_equal_eager_and_keep_raw_change_guards(tmp_path):
    items, codes, slots = aggregate_fixture()
    raw_evidence, _ = preview_fixture()
    raw = raw_evidence['source_recordings'][0]['children']['records']
    kpi = calculate_kpis(source_records(raw_evidence['source_recordings'][0])).team_kpi
    for item in items:
        item['recording'].update(legacyGiId='imported', kpi=dict(kpi))
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    heads = {f'matches/{i["match_id"]}/recordings/{i["side"]}': i['recording'] for i in items}
    paths = {f'{path}/records': deepcopy(raw) for path in heads}
    versions = {path: 'v1' for path in paths}

    def snapshot(path, data, ident=None):
        return SimpleNamespace(id=ident or path.rsplit('/', 1)[-1], reference=SimpleNamespace(path=path),
            exists=True, update_time=SimpleNamespace(isoformat=lambda: versions.get(path.rsplit('/', 1)[0], 'v1')),
            to_dict=lambda: deepcopy(data))

    class Query:
        def __init__(self, path):
            self.path = path
        def limit(self, _):
            return self
        def select(self, _):
            return self
        def stream(self, **kwargs):
            return (snapshot(f'{self.path}/{r["id"]}', r['data'], r['id']) for r in paths[self.path])

    source = object.__new__(delivery.SourceCapture)
    source.documents, source.queries = {}, []
    source.did = SimpleNamespace(document=lambda path: SimpleNamespace(path=path), collection=Query,
        get_all=lambda refs, **kwargs: (snapshot(ref.path, heads[ref.path]) for ref in refs))
    source.target = object()
    code_rows = [{'id': str(n), **row} for n, row in enumerate(codes)]
    def rows(client, path, filters=(), **kwargs):
        if path in paths:
            return delivery.SourceCapture.rows(source, client, path, filters, **kwargs)
        return fixtures if client is source.did else code_rows if path == 'code' else []
    source.rows = rows
    source.get_many = lambda paths: capture_batch_documents(source, paths)
    source.capture_aggregate_review_sources = lambda *_: pytest.fail('Must not retain all imported RAW')
    slot_path = tmp_path / 'slots.json'
    slot_path.write_text(json.dumps(slots), encoding='utf-8')
    scope = {'seasonId': '20242025', 'mode': 'aggregates', 'roundFrom': 1, 'roundTo': 1}
    report, guards = source.capture(scope, slot_path)
    assert report['validation_passed'], report['errors']
    setup = plan_new_season('2024-2025', fixtures, code_rows, {'code': code_rows}, slots,
                            require_complete_code=True, require_slots=True)
    eager_evidence = {'did_matches': fixtures, 'source_recordings': [
        {**i, 'children': {'records': deepcopy(raw)}} for i in items],
        'target_existing': {'code': code_rows}, 'ai_samples': {'code': code_rows}}
    eager = delivery.generate_masters(eager_evidence, fixtures, items, setup['slots'], setup, 'aggregates',
        selected_fixtures=fixtures, fixture_numbers=delivery.round_fixture_numbers(fixtures))
    assert report['documents'] == eager['documents']
    assert len(guards['queries']) == len(items)
    source.assert_fresh(guards)
    versions[next(iter(paths))] = 'v2'
    with pytest.raises(BackendError) as changed:
        source.assert_fresh(guards)
    assert changed.value.code == 'aifootballx_source_changed'


def test_0087_apx_waiver_requires_exact_fixture_raw_delta_and_saved_rating():
    args = dict(match_id='20242025eplj2rgn13na28rd2b8q0087', side='H',
                team_id='E-EV', opponent_id='E-FU', metric='APX', imported=True,
                excluded_raw=True, stored_dap=271, original_dap=271,
                calculated_dap=270, stored_rating=67.75, baseline=400)
    assert approved_apx_difference(**args)
    for key, value in dict(match_id='another-match', side='A', team_id='E-AR',
                           opponent_id='E-CH', metric='TPX', imported=False,
                           excluded_raw=False, stored_dap=272, original_dap=272,
                           calculated_dap=269, stored_rating=68.0, baseline=450).items():
        assert not approved_apx_difference(**{**args, key: value}), key


def test_contract_resolution_keeps_histories_and_prefers_nonzero_kit_and_explicit_end():
    base = {'teamId': 'E-H', 'from': '2020-01-01', 'no': '0', 'to': None}
    records = [base, dict(base, no='42', to='2026-09-02'), {**base, 'from': '2021-01-01'}]
    before = deepcopy(records)
    result = resolve_contract_duplicates(records)
    assert len(result) == 2 and result[0]['no'] == '42' and result[0]['to'] == '2026-09-02'
    assert result[1]['no'] == '0'
    assert records == before


def test_francis_end_uses_creation_order_not_batch_repair_order():
    old = {'teamId': 'E-LT', 'from': '2023-05-31', 'to': '2023-09.02',
           'createdAt': '2026-09-09T07:04:05Z', 'updatedAt': '2026-10-02T07:10:19.114589Z'}
    new = dict(old, to='2023-08-31', createdAt='2026-10-01T07:02:51Z', updatedAt='2026-10-02T07:10:19.114543Z')
    assert resolve_contract_duplicates([old, new])[0]['to'] == '2023-08-31'
    for left, right in [(dict(old, createdAt=None), new), (old, dict(new, createdAt=old['createdAt']))]:
        with pytest.raises(ValueError, match='Conflicting DID contract identity'):
            resolve_contract_duplicates([left, right])
    with pytest.raises(ValueError, match='field no'):
        resolve_contract_duplicates([dict(old, no='11'), dict(old, no='42')])


def test_overlay_preserves_operating_fields_but_replaces_generated_nested_maps():
    old = {'Coach': 'coach', 'Captain': 'captain', 'PDF': None, 'W-TOT': 8,
           'W-TOT2': 11, 'calculation': {'removed': 1, 'kept': 2}, 'GOAL': 0}
    new = {'GOAL': 4, 'calculation': {'kept': 3}}
    result = delivery.delivery_payload('dMST', new, old)
    assert result == {**old, **new}
    assert result['calculation'] == {'kept': 3}
    assert old['calculation']['removed'] == 1 and new['GOAL'] == 4


def test_overlay_removes_absent_generated_fields_but_keeps_operating_notes():
    result = delivery.delivery_payload('multiSheet_ALL', {'DTP-H1-0-5': 1},
        {'DTP-H1-0-5': 2, 'DTP-H3-0-5': 9, 'Coach': 'manual'})
    assert result == {'DTP-H1-0-5': 1, 'Coach': 'manual'}
    result = delivery.delivery_payload('rank', {'WRK1': 1}, {'WRK21': 21, 'note': 'keep', 'WGR1': 2})
    assert result == {'WRK1': 1, 'note': 'keep'}


def test_kpi_builder_never_synthesizes_raw_from_obsolete_path_metadata(monkeypatch):
    event = KpiRecord('one', 'H1', 20, 0, 'S', 'X', 2, legacy_path_id='current',
        legacy_path_type='DTP', legacy_path_ttp=True, legacy_flags={'shot': True})
    record = SimpleNamespace(half=event.half, halfSeconds=event.seconds, seq=event.seq,
        act=event.act, res=event.res, area=event.area, playerId=None, shootPosX=None,
        shootPosY=None, shootDspRange=None, isShot=None, createdBy='legacy-import',
        createdAt=datetime(2026, 1, 1, tzinfo=timezone.utc), legacyPathId='current',
        legacyPathType='DTP', legacyPathTtp=True, legacyKpiFlags={'shot': True}, bapReason=None)
    source = SimpleNamespace(records=[('one', record)], fingerprint='raw-version',
        recording=SimpleNamespace(kpi=RecordingKpi(**{**calculate_kpis([event]).team_kpi, 'DTS': 0}),
                                 kpiVersion=1, kpiSourceFingerprint=None, lineup={}),
        paths=[('obsolete', SimpleNamespace(gtId='obsolete', ptype='DTP', ttp=True))])
    saved = []
    data = SimpleNamespace(read_match_kpi_source=lambda *args: source,
        list_player_stats=lambda *args: {}, save_recording_kpi=lambda *args, **kwargs: saved.append(kwargs))
    monkeypatch.setattr(BuildMatchKpis, '_save_data_artifact', staticmethod(lambda *args: None))
    result = BuildMatchKpis(data).rebuild_for_logic_change('match', 'H')
    assert not result.validation_failed and len(saved) == 1
    assert saved[0]['kpi'].DTP == 1 and saved[0]['kpi'].TTP == 1 and saved[0]['kpi'].DTS == 1

    source.recording.kpi = source.recording.kpi.model_copy(update={'DTS': 2})
    result = BuildMatchKpis(data).rebuild_for_logic_change('match', 'H')
    assert result.validation_failed and len(saved) == 1


def test_preserved_master_fields_are_allowed_only_when_unchanged_in_baseline():
    old = {'m_id': 1, 'Coach': 'manual', 'Captain': 'manual-captain'}
    result = delivery.finish_delivery([{'collection': 'Manager', 'document_id': 'one', 'data': {'m_id': 2}}],
        [], [], {'Manager': [{'id': 'one', 'data': old}]}, 'all')
    doc = result['documents'][0]
    assert doc['data'] == dict(old, m_id=2)
    delivery.validate_document(doc)
    doc['data']['Coach'] = 'unreviewed-change'
    with pytest.raises(BackendError, match='Unowned fields'):
        delivery.validate_document(doc)


def test_preserved_metadata_keeps_firestore_timestamp_and_nested_types():
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    current = {'createdAt': stamp, 'manual': {'timestamp': stamp}, 'calculation': {'removed': 1}}
    reviewed = delivery.delivery_payload('dMST', {'calculation': {'new': 2}}, delivery.encode(current))
    payload = delivery.firestore_payload({'collection': 'dMST', 'data': reviewed}, current)
    assert payload['createdAt'] == stamp and isinstance(payload['createdAt'], datetime)
    assert payload['manual']['timestamp'] == stamp
    assert payload['calculation'] == {'new': 2}


@pytest.mark.parametrize('value,expected', [(10.685, 10.68), (9.435, 9.43), (10.185, 10.18),
                                           (99.9999, 99.99), (0, 0), (10.68, 10.68)])
def test_delivery_ratings_truncate_two_decimals_without_mutating_source(value, expected):
    assert rating_two_decimals(value) == expected
    original = {'P-JMX': value, 'P-APX': value, 'P-DTP': 7, 'P-SSR': .123456}
    result = delivery.delivery_payload('vibePlayer', original)
    assert result['P-JMX'] == result['P-APX'] == expected
    assert result['P-DTP'] == 7 and result['P-SSR'] == .123
    assert original['P-JMX'] == value


@pytest.mark.parametrize('reverse', [False, True])
def test_scientific_path_id_binds_only_the_same_event_in_both_directions(reverse):
    raw, scientific = '67076605852888.11901468', '6.70766E+13'
    event = dict(gm_id='match', t_code='TEAM', gr_half='H1', gr_half_seconds=5,
                 gt_id=raw, p_id='7', gr_act_code='P', gr_res_code='O', gr_pos_x=20, gr_pos_y=30)
    old = dict(event, gt_id=scientific)
    if reverse:
        event, old = old, event
    rows = [{'id': 'existing', 'data': old}]
    assert delivery.path_ids_equivalent(raw, scientific)
    assert delivery.path_ids_equivalent(scientific, raw)
    assert delivery.matching_rows('TACTIC', event, rows) == rows
    assert not delivery.matching_rows('TACTIC', dict(event, gr_half_seconds=6), rows)
    assert not delivery.path_ids_equivalent('67079999999999', scientific)
    assert not delivery.path_ids_equivalent('hex-path', scientific)


def test_scientific_path_mapping_keeps_ambiguity_visible():
    event = dict(gm_id='match', t_code='TEAM', gr_half='H1', gr_half_seconds=5,
                 gt_id='6.70766E+13', p_id='7', gr_act_code='P', gr_res_code='O')
    rows = [{'id': str(n), 'data': dict(event, gt_id=value)} for n, value in enumerate([
        '67076605852888.11901468', '67076605852889.11901468'])]
    assert len(delivery.matching_rows('TACTIC', event, rows)) == 2


def test_player_history_uses_did_team_start_identity_and_preserves_sentinels():
    evidence, setup = master_fixture()
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '0000.00.00', 'to': '2024.01.01', 'no': 7},
        {'teamId': 'E-A', 'leagueId': 'EPL', 'from': '2024.01.02', 'to': '2024.02.01', 'no': 8},
        {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2024.02.02', 'to': None, 'no': 9},
    ]}
    original = deepcopy(evidence)
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    players = docs(report, 'Player')
    assert len(players) == 3
    assert {(p['t_code'], p['pt_begin'], p['pt_end']) for p in players} == {
        ('E-H', '0000.00.00', '2024.01.01'), ('E-A', '2024.01.02', '2024.02.01'),
        ('E-H', '2024.02.02', '9999.99.99')}
    assert len({delivery.natural_key('Player', p) for p in players}) == 3
    assert len(docs(report, 'playerDB')) == 1
    assert docs(report, 'playerDB')[0]['P-7'] == 'E-H'
    assert evidence == original
    for doc in report['documents']:
        evidence['target_existing'].setdefault(doc['collection'], []).append(
            {'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    before = {delivery.natural_key('Player', d['data']): d['document_id']
              for d in report['documents'] if d['collection'] == 'Player'}
    evidence['target_existing']['Player'][0]['data']['p_id_old'] = 'FOREIGN-999'
    evidence['player_contracts']['0000000001'][-1]['to'] = '2024.06.30'
    closed = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert closed['validation_passed'], closed['errors']
    assert any(p['p_id_old'] == 'FOREIGN-999' for p in docs(closed, 'Player'))
    assert {delivery.natural_key('Player', d['data']): d['document_id']
            for d in closed['documents'] if d['collection'] == 'Player'} == before


def test_master_preserves_player_document_and_alias_when_linked_contract_dates_change():
    evidence, setup = master_fixture()
    evidence['player_contracts'] = {'0000000001': [
        {'_id': 'stable-contract', 'teamId': 'E-H', 'leagueId': 'EPL',
         'from': '2023.01.01', 'to': None, 'no': 7},
    ]}
    original = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert original['validation_passed'], original['errors']
    player = next(doc for doc in original['documents'] if doc['collection'] == 'Player')
    assert player['data']['DID_CONTRACT_ID'] == 'stable-contract'
    for doc in original['documents']:
        values = deepcopy(doc['data'])
        if doc['collection'] == 'Player':
            values['p_id_old'] = 'HISTORICAL-ALIAS'
        evidence['target_existing'].setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': values})
    evidence['player_contracts']['0000000001'][0].update({'from': '2022.12.31', 'to': '2024.06.29', 'no': 52})
    changed = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert changed['validation_passed'], changed['errors']
    updated = next(doc for doc in changed['documents'] if doc['collection'] == 'Player')
    assert updated['document_id'] == player['document_id']
    assert updated['data']['pt_begin'] == '2022.12.31' and updated['data']['pt_end'] == '2024.06.29'
    assert updated['data']['p_id_old'] == 'HISTORICAL-ALIAS'


def test_player_period_cannot_be_rebound_to_a_different_explicit_did_contract():
    value = {'p_id': 1, 'PlSeason': '2026-2027', 'l_code': 'EPL',
             't_code': 'E-H', 'pt_begin': '2026.08.01', 'DID_CONTRACT_ID': 'new-contract'}
    row = {'id': 'original', 'data': {**value, 'DID_CONTRACT_ID': 'other-contract'}}
    with pytest.raises(ValueError, match='different DID contract'):
        delivery.matching_rows('Player', value, [row])


def test_player_dtp_is_maker_plus_assister_not_paths_buildup_or_shots():
    assert delivery.player_tactical_participation(dict(DTM=2, DTA=3, DTB=9, DTS=7, DTP=11)) == 5
    assert delivery.player_tactical_participation(dict(DTM=0, DTA=0, DTB=2, DTS=1, DTP=3)) == 0


@pytest.mark.parametrize('half', ['H3', 'H4'])
def test_extra_half_events_do_not_block_delivery_or_change_source(half):
    evidence, mid = preview_fixture()
    item = evidence['source_recordings'][0]
    extra = deepcopy(item['children']['records'][0])
    extra['id'] = 'test-extra-half'
    extra['data'].update(half=half, halfSeconds=0)
    item['children']['records'].append(extra)
    before = deepcopy(evidence)
    result = build(evidence, mid)
    assert result['validation_passed'], result['errors']
    assert any('excluded from delivery eligibility' in warning for warning in result['warnings'])
    assert all(d['data'].get('gr_half') not in ('H3', 'H4') for d in result['documents'])
    assert evidence == before


@pytest.mark.parametrize('extra_half', [False, True])
def test_shared_player_kpi_calculation_preserves_complete_preview(monkeypatch, extra_half):
    evidence, mid = preview_fixture()
    if extra_half:
        extra = deepcopy(evidence['source_recordings'][0]['children']['records'][0])
        extra['id'] = 'reuse-extra-half'
        extra['data'].update(half='H3', halfSeconds=0)
        evidence['source_recordings'][0]['children']['records'].append(extra)
    expected = build(evidence, mid)
    assert expected['validation_passed'], expected['errors']
    original = delivery.calculate_kpis
    calls = []

    def counted(records):
        calls.append(tuple(r.id for r in records))
        return original(records)

    monkeypatch.setattr(delivery, 'calculate_kpis', counted)
    assert build(evidence, mid) == expected
    assert len(calls) == (3 if extra_half else 2)
    if extra_half:
        assert sum('reuse-extra-half' in ids for ids in calls) == 1


@pytest.mark.parametrize('fail_second_chunk', [False, True])
def test_preview_read_cache_is_shared_only_within_job_and_discarded_on_exit(service, fail_second_chunk):
    svc = service[0]
    caches = []

    class CachedSource(delivery.SourceCapture):
        def __init__(self):
            super().__init__(SimpleNamespace(project='jpd-did'), SimpleNamespace(project='aifootballx'))

        def split_scopes(self, scope):
            return [{**scope, 'roundFrom': n, 'roundTo': n} for n in (1, 2)]

        def capture(self, scope, slot_path):
            cache = self.preview_read_cache
            caches.append(cache)
            if scope['roundFrom'] == 1:
                assert cache.get('probe') is None
                cache.put('probe', {'captured': True})
            else:
                assert cache.get('probe') == {'captured': True}
                if fail_second_chunk:
                    raise BackendError('failed capture', 409, 'aifootballx_validation_failed')
            return Source().capture(scope, slot_path)

        def assert_fresh(self, guards):
            assert self.preview_read_cache is None
            assert all(cache.bytes == 0 for cache in caches)
            return super().assert_fresh(guards)

    svc.source_factory = CachedSource
    for _ in range(2):
        job = svc.preview({'seasonId': '20232024', 'mode': 'matches'}, 'operator')
        assert svc.store.job(job, 'operator')['state'] == ('failed' if fail_second_chunk else 'validated')
    assert caches[0] is caches[1] and caches[2] is caches[3] and caches[0] is not caches[2]
    assert all(not cache.entries and cache.bytes == 0 for cache in caches)


def test_extra_half_rating_baseline_waiver_requires_the_full_raw_explanation():
    evidence, mid = preview_fixture()
    item = evidence['source_recordings'][0]
    for row in item['children']['records']:
        row['data'].update(legacyPathId='main', legacyPathType='DTP', legacyPathTtp=True,
            legacyKpiFlags={'tap': True, 'dap': True,
                            'shot': row['id']=='shot', 'goal': row['id']=='shot'})
    extra = deepcopy(item['children']['records'][0])
    extra['id'] = 'extra-dap'
    extra['data'].update(half='H4', halfSeconds=0, legacyPathId='extra',
                         legacyPathType='UPP', legacyPathTtp=False)
    item['children']['records'].append(extra)
    full = calculate_kpis(delivery.source_records(item, include_extra_halves=True)).team_kpi
    item['recording']['kpi'] = full
    item['recording']['teamRating']['apx'] = full['DAP'] / 4
    result = build(evidence, mid)
    assert result['validation_passed'], [c for c in result['checks'] if not c['passed']]
    assert any(c['name']=='H:APX-baseline' and c.get('excluded_extra_halves') for c in result['checks'])
    item['recording']['teamRating']['apx'] += 2
    assert not build(evidence, mid)['validation_passed']


def test_reviewed_path_correction_does_not_certify_a_rating_from_old_kpi():
    evidence, old_mid = preview_fixture()
    mid = '20242025eplj2rgn13na28rd2b8q0070'
    evidence['did_matches'][0]['id'] = mid
    for item in evidence['source_recordings']:
        item['match_id'] = mid
    item = evidence['source_recordings'][0]
    item['recording']['kpi']['DTP'] += 5
    item['recording']['kpi']['TTP'] += 11
    result = build(evidence, mid)
    checks = {c['name']: c for c in result['checks']}
    assert checks['H:source-KPI-DTP']['passed']
    assert checks['H:source-KPI-TTP']['passed']
    assert not checks['H:reviewed-KPI-rebuild']['passed']


@pytest.mark.parametrize('legacy', [False, True])
def test_ssr_excludes_own_in_team_cumulative_and_rating_inputs_without_changing_goals(legacy):
    def record(ident, half, seconds, result, player, goal):
        return KpiRecord(ident, half, seconds, 0, 'S', result, 4, player_id=player,
            legacy_path_id=ident if legacy else None, legacy_path_type='STP' if legacy else None,
            legacy_path_ttp=False if legacy else None,
            legacy_flags={'shot': player!='OWN', 'goal': goal} if legacy else None)
    records = [record('normal', 'H1', 10, 'GOAL', 'scorer', True),
               record('own', 'H2', 300, 'GOAL', 'OWN', True),
               record('miss', 'H2', 600, 'X', 'shooter', False)]
    result = calculate_kpis(records)
    assert result.team_kpi['GOAL']==2 and result.team_kpi['OG']==1 and result.team_kpi['SHOT']==2
    assert result.team_kpi['SSR']==.5
    assert 'OWN' not in result.player_kpis
    values = delivery.intervals(records, result)
    assert sum(values['GOAL'])==2 and sum(values['SHOT'])==2
    assert values['SSR'][10:13]==[1, 1, .5]
    rating = calculate_team_kpi_5min(records, {'H1': 2700, 'H2': 3000})
    # Rating intervals feed JMX only, which excludes OWN goals like the Excel multiSheet.
    assert rating[11]['GOAL']==1 and rating[11]['SSR']==1
    assert rating[-1]['GOAL']==1 and rating[-1]['SSR']==.5
    zero = calculate_kpis([records[1]])
    assert zero.team_kpi['GOAL']==1 and zero.team_kpi['SHOT']==0 and zero.team_kpi['SSR']==0


def test_imported_og_placeholder_is_audited_without_requiring_new_input_kpi_post():
    evidence, mid = preview_fixture()
    item = evidence['source_recordings'][0]
    for row in item['children']['records']:
        row['data'].update(legacyPathId='main', legacyPathType='DTP', legacyPathTtp=True,
            legacyKpiFlags={'tap': True, 'dap': True,
                            'shot': row['id']=='shot', 'goal': row['id']=='shot'})
    own = deepcopy(item['children']['records'][-1])
    own['id']='own'
    own['data'].update(half='H2', halfSeconds=100, playerId='OWN', legacyPathId='own',
        legacyPathType='STP', legacyPathTtp=False, legacyKpiFlags={'goal': True})
    item['children']['records'].append(own)
    raw = calculate_kpis(delivery.source_records(item)).team_kpi
    item['recording'].update(legacyGiId='imported', kpi={**raw, 'OG': 0})
    item['recording']['teamRating'].update(apx=raw['DAP']/4, tpx=raw['DTP']/12*100,
        fpx=(min(raw['SHOT']/15*100, 99.9)+min(raw['GOAL']/3*100, 99.9))/2)
    result = build(evidence, mid)
    assert result['validation_passed'], [c for c in result['checks'] if not c['passed']]
    goal_sheet = next(d['data'] for d in result['documents']
                      if d['collection']=='multiSheet_GOAL' and d['data']['team_type']=='HOME')
    assert sum(v for k,v in goal_sheet.items() if k.startswith('GOAL-H')) == raw['GOAL'] - raw['OG']
    assert goal_sheet['GOAL-H2-0-5'] == 0
    check = next(c for c in result['checks'] if c['name']=='H:source-KPI-OG')
    assert check['legacy_og_placeholder'] and not check['actual_passed']
    assert item['recording']['kpi']['OG']==0
    evidence['target_existing']['playerGoal']=[{'id':'old-own', 'data':{
        'gm_id':mid,'IDX_CODE':'HX','gr_half':'H2','gr_half_seconds':100,'p_id':'OWN'}}]
    for current in evidence['source_recordings']:
        rating=current['recording']['teamRating']
        rating.update({metric+'Grade':delivery.grade(rating[metric]) for metric in ('apx','tpx','fpx')})
    full=delivery.generate_delivery(evidence,evidence['did_matches'],[],{}, {'documents':[]},match_only=True)
    assert full['validation_passed'], full['errors']
    assert full['excluded_existing_documents'][0]['document_id']=='old-own'
    assert not any(d['collection']=='playerGoal' and d['data'].get('p_id')=='OWN' for d in full['documents'])
    evidence['target_existing']['playerGoal'][0]['data']['gr_half_seconds']=101
    mismatch=delivery.generate_delivery(evidence,evidence['did_matches'],[],{}, {'documents':[]},match_only=True)
    assert not mismatch['validation_passed']
    item['recording'].pop('legacyGiId')
    assert not build(evidence, mid)['validation_passed']


def test_imported_reviewed_path_delta_does_not_require_a_kpi_post_but_still_checks_ratings():
    evidence, _ = preview_fixture()
    mid='20242025eplj2rgn13na28rd2b8q0070'
    evidence['did_matches'][0]['id']=mid
    for item in evidence['source_recordings']: item['match_id']=mid
    item=evidence['source_recordings'][0]
    for row in item['children']['records']:
        row['data'].update(legacyPathId='main', legacyPathType='DTP', legacyPathTtp=True,
            legacyKpiFlags={'tap': True, 'dap': True,
                            'shot': row['id']=='shot', 'goal': row['id']=='shot'})
    raw=calculate_kpis(delivery.source_records(item)).team_kpi
    item['recording'].update(legacyGiId='imported', kpi={**raw, 'DTP':raw['DTP']+5, 'TTP':raw['TTP']+11})
    item['recording']['teamRating'].update(apx=raw['DAP']/4, tpx=raw['DTP']/12*100)
    result=build(evidence, mid)
    assert result['validation_passed'], [c for c in result['checks'] if not c['passed']]
    assert next(c for c in result['checks'] if c['name']=='H:reviewed-import-KPI-difference')['passed']
    item['recording']['teamRating']['apx']+=2
    assert not build(evidence, mid)['validation_passed']


def test_confirmed_dtp_is_placed_at_its_final_shot_like_excel():
    def record(ident, seconds, act, result, flags):
        return KpiRecord(ident, 'H1', seconds, 0, act, result, 2,
                         legacy_path_id='path', legacy_path_type='DTP', legacy_path_ttp=True,
                         legacy_flags=flags)
    records = [record('pass', 290, 'P', 'O', {'dap': True}),
               record('shot', 299, 'S', 'O', {'shot': True}),
               record('result', 300, '', 'X', {}),
               record('unrelated-later-touch', 601, 'P', 'X', {})]
    bins = delivery.intervals(records, calculate_kpis(records))
    # Shot 04:59, result 05:00: Excel multiSheet places the DTP at the shot.
    assert bins['DTP'][0] == 1 and bins['DTP'][1] == 0 and bins['DTP'][2] == 0
    with pytest.raises(ValueError, match='result is missing'):
        delivery.intervals(records[:2], calculate_kpis(records[:2]))


@pytest.mark.parametrize('collection', sorted(delivery.EXCLUDED_COLLECTIONS))
def test_excluded_collections_cannot_reach_the_writer(collection):
    with pytest.raises(BackendError, match='Invalid delivery collection'):
        delivery.validate_document({'collection': collection, 'document_id': 'id', 'data': {'value': 1}})
    assert collection not in delivery.MATCH_COLLECTIONS
    assert collection not in delivery.MASTER_COLLECTIONS


def test_full_replacement_removes_old_fields_and_guards_the_entire_baseline(monkeypatch):
    from firebase_admin import firestore
    monkeypatch.setattr(firestore, 'transactional', lambda fn: fn)
    old = {'m_id': 10, 'uid': 'one', 'obsolete': 99, 'updatedAt': datetime(2026, 1, 1, tzinfo=timezone.utc)}
    current = {'Manager/one': old}
    writes = []
    class Ref:
        def __init__(self, path): self.path = path
        def document(self, ident): return Ref(self.path + '/' + ident)
        def get(self, transaction):
            return SimpleNamespace(exists=self.path in current, to_dict=lambda: current.get(self.path))
    class Transaction:
        def set(self, ref, value, merge=False):
            writes.append((ref.path, merge))
            current[ref.path] = deepcopy(value)
    client = SimpleNamespace(project='aifootballx', collection=lambda name: Ref(name), transaction=Transaction)
    doc = document()
    doc.update(existed=True, baseline=delivery.replacement_baseline(doc['data'], delivery.encode(old)))
    assert delivery.FirestoreWriter(client).send(doc, 'preview') == 'success'
    assert current['Manager/one'] == doc['data']
    assert ('Manager/one', False) in writes
    with pytest.raises(BackendError, match='document changed'):
        delivery.decide_merge(doc, dict(old, obsolete=100))


def test_rating_request_preserves_legacy_flags_and_own_goal_team_inputs(monkeypatch):
    flags = {'shot': False, 'goal': True}
    record = SimpleNamespace(half='H1', halfSeconds=20, seq=0, act='S', res='GOAL', area=2,
        playerId='OWN', shootPosX=0, shootPosY=0, shootDspRange=None, isShot=None,
        createdBy='legacy-import', createdAt=datetime(2026, 1, 1, tzinfo=timezone.utc),
        legacyPathId='path', legacyPathType='STP', legacyPathTtp=False, legacyKpiFlags=flags, bapReason=None)
    kpi = {'GOAL': 2, 'OG': 1, 'SHOT': 1, 'SSR': 1}
    scorer = SimpleNamespace(**{**vars(record), 'playerId': '0000000001', 'halfSeconds': 19,
        'legacyPathId': 'scorer-path', 'legacyKpiFlags': {'shot': True, 'goal': True}})
    source = SimpleNamespace(records=[('record', record), ('scorer', scorer)],
        recording=SimpleNamespace(kpi=SimpleNamespace(model_dump=lambda **kwargs: kpi), kpiVersion=1,
            teamRating=None, ratingBasedOn=None, teamId='T1', opponentTeamId='T2', halves={}),
        match=SimpleNamespace(leagueId='EPL', seasonId='20262027', matchType='league', round=1))
    captured = {}
    def intervals(records, ends):
        captured['records'] = records
        team = calculate_kpis(records).team_kpi
        return [{**team, 'GOAL': team['GOAL'] - team['OG']}] * 20
    def request(body):
        captured['body'] = body
        raise RuntimeError('offline request captured')
    monkeypatch.setattr('backend.build.build_match_rating.calculate_team_kpi_5min', intervals)
    monkeypatch.setattr(BuildMatchRating, '_request_rating', staticmethod(request))
    data = SimpleNamespace(read_match_kpi_source=lambda *args: source, list_player_stats=lambda *args: {})
    with pytest.raises(RuntimeError, match='offline request captured'):
        BuildMatchRating(data).build('match', 'H', force=True)
    assert captured['records'][0].legacy_flags == flags
    # Team KPI keeps the OWN goal; JMX interval inputs exclude it.
    assert captured['body']['teamKpi1min'][-1]['GOAL'] == 1
    assert captured['body']['teamKpi'] == kpi
    # Approved import OG=0 needs no KPI POST or source rewrite. Its request
    # must still carry RAW OG and the same OWN-exclusive success ratio.
    source.recording.legacyGiId='legacy'
    kpi['OG']=0
    with pytest.raises(RuntimeError, match='offline request captured'):
        BuildMatchRating(data).build('match', 'H', force=True)
    assert kpi['OG']==0 and captured['body']['teamKpi']['OG']==1
    assert captured['body']['teamKpi']['SSR']==1


def test_rating_cache_requires_exact_current_input_fingerprint(monkeypatch):
    event=SimpleNamespace(half='H1',halfSeconds=20,seq=0,act='S',res='GOAL',area=2,
        playerId='p',shootPosX=0,shootPosY=0,shootDspRange=None,isShot=None,
        createdBy='legacy-import',createdAt=datetime(2026,1,1,tzinfo=timezone.utc),
        legacyPathId='path',legacyPathType='STP',legacyPathTtp=False,
        legacyKpiFlags={'shot':True,'goal':True,'dap':True},bapReason=None)
    raw=KpiRecord('event','H1',20,0,'S','GOAL',2,'p',legacy_path_id='path',
                  legacy_path_type='STP',legacy_flags=event.legacyKpiFlags)
    kpi=calculate_kpis([raw]).team_kpi
    source=SimpleNamespace(records=[('event',event)],fingerprint='source-v1',
        recording=SimpleNamespace(kpi=SimpleNamespace(model_dump=lambda **kw:kpi),kpiVersion=1,
            ratingBasedOn=1,teamRating={'jmx':50},ratingInputFingerprint=None,
            teamId='T1',opponentTeamId='T2',halves={}),
        match=SimpleNamespace(leagueId='EPL',seasonId='20262027',matchType='league',round=1))
    requests=[]
    def request(body):
        requests.append(deepcopy(body))
        return {'teamRating':{'jmx':50,'jmxSeries':[50]*20,'apx':.25,'apxGrade':'F',
                'tpx':0,'tpxGrade':'F','fpx':20,'fpxGrade':'F'},'playerRatings':[],'jmxSeries1min':[50]*92}
    def save(*args,**kwargs):
        source.recording.ratingInputFingerprint=kwargs['input_fingerprint']
        source.recording.teamRating=kwargs['team_rating']
        return 0
    monkeypatch.setattr(BuildMatchRating,'_request_rating',staticmethod(request))
    data=SimpleNamespace(read_match_kpi_source=lambda *a:source,
                         list_player_stats=lambda *a:{},save_recording_rating=save)
    builder=BuildMatchRating(data)
    assert not builder.build('match','H').unchanged
    assert len(requests)==1 and source.recording.ratingInputFingerprint
    assert builder.build('match','H').unchanged and len(requests)==1
    source.recording.ratingInputFingerprint='obsolete-policy'
    assert not builder.build('match','H').unchanged and len(requests)==2


def test_rating_rejects_inconsistent_final_interval_before_request(monkeypatch):
    event=SimpleNamespace(half='H1',halfSeconds=20,seq=0,act='S',res='GOAL',area=2,
        playerId='p',shootPosX=0,shootPosY=0,shootDspRange=None,isShot=None,
        createdBy='legacy-import',createdAt=datetime(2026,1,1,tzinfo=timezone.utc),
        legacyPathId='path',legacyPathType='STP',legacyPathTtp=False,
        legacyKpiFlags={'shot':True,'goal':True,'dap':True},bapReason=None)
    raw=KpiRecord('event','H1',20,0,'S','GOAL',2,'p',legacy_path_id='path',
                  legacy_path_type='STP',legacy_flags=event.legacyKpiFlags)
    kpi=calculate_kpis([raw]).team_kpi
    source=SimpleNamespace(records=[('event',event)],recording=SimpleNamespace(
        kpi=SimpleNamespace(model_dump=lambda **kw:kpi),kpiVersion=1,teamId='T1',opponentTeamId='T2',halves={}),
        match=SimpleNamespace(leagueId='EPL',seasonId='20262027',matchType='league',round=1))
    monkeypatch.setattr('backend.build.build_match_rating.calculate_team_kpi_5min',
                        lambda *a:[{**kpi,'DAP':kpi['DAP']+5}]*20)
    monkeypatch.setattr(BuildMatchRating,'_request_rating',staticmethod(lambda b:pytest.fail('Request must be blocked')))
    with pytest.raises(BackendError) as rejected:
        BuildMatchRating(SimpleNamespace(read_match_kpi_source=lambda *a:source,list_player_stats=lambda *a:{})).build('match','H')
    assert rejected.value.code=='rating_interval_kpi_mismatch'


def test_legacy_dtp_needs_its_shot_result_and_is_placed_at_the_shot():
    def record(ident, seconds, act, result, flags):
        return KpiRecord(ident, 'H1', seconds, 0, act, result, 2,
                         legacy_path_id='path', legacy_path_type='DTP', legacy_path_ttp=True,
                         legacy_flags=flags)
    records = [record('pass', 10, 'P', 'O', {'dap': True}),
               record('shot', 299, 'S', 'O', {'shot': True}),
               record('result', 300, '', 'X', {})]
    snapshots = calculate_team_kpi_5min(records)
    bins = delivery.intervals(records, calculate_kpis(records))
    assert snapshots[0]['DTP'] == bins['DTP'][0] == 1
    assert snapshots[1]['DTP'] == 1 and bins['DTP'][1] == 0
    assert snapshots[-1]['DTP'] == 1
    with pytest.raises(ValueError, match='result is missing'):
        calculate_team_kpi_5min(records[:2])


def test_modern_rating_input_uses_same_finalized_dap_flags_as_delivery_intervals():
    records=[KpiRecord('first','H1',299,0,'P','O',2,'p'),
             KpiRecord('second','H1',301,1,'P','X',2,'p')]
    computed=calculate_kpis(records)
    bins=delivery.intervals(records,computed)
    snapshots=calculate_team_kpi_5min(records)
    assert snapshots[0]['DAP']==bins['DAP'][0]==1
    assert snapshots[1]['DAP']==sum(bins['DAP'][:2])==2
    assert calculate_kpis(records[:1]).team_kpi['DAP']==0
    for index, snapshot in enumerate(snapshots):
        for field in ('DAP','DTP','SHOT','GOAL'):
            assert snapshot[field]==sum(bins[field][:index+1])
        assert snapshot['SSR']==bins['SSR'][index]


def test_last_rating_bucket_keeps_stoppage_records_even_with_a_short_stored_half_duration():
    records = [KpiRecord('late-shot', 'H2', 3301, 0, 'S', 'GOAL', 2, 'p')]
    assert calculate_team_kpi_5min(records, {'H2': 2900})[-1]['GOAL'] == 1


def test_h4_player_eligibility_waives_only_differences_explained_by_the_excluded_records():
    evidence, mid = preview_fixture()
    item = evidence['source_recordings'][0]
    pid = '0000000007'
    for row in item['children']['records']:
        row['data']['playerId'] = pid
    extra = deepcopy(item['children']['records'][0])
    extra['id'] = 'extra-h4'
    extra['data'].update(half='H4', halfSeconds=0)
    item['children']['records'].append(extra)
    full = calculate_kpis(delivery.source_records(item, include_extra_halves=True))
    item['recording']['kpi'] = full.team_kpi
    item['recording']['lineup'][pid] = {'type': 'START', 'pos': 'MF'}
    item['children']['playerStats'] = [{'id': pid, 'data': {
        **full.player_kpis[pid], 'ratingBasedOn': 1, 'apx': 70, 'tpx': 60, 'fpx': 50, 'jmx': 5}}]
    evidence['player_profiles'][pid] = {'name': 'Player'}
    evidence['player_contracts'][pid] = [{'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023-01-01'}]
    before = deepcopy(evidence)
    result = build(evidence, mid)
    assert result['validation_passed'], (result['errors'], [c for c in result['checks'] if not c['passed']])
    assert any(c.get('excluded_extra_halves') for c in result['checks'])
    assert evidence == before
    item['children']['playerStats'][0]['data']['TAP'] += 1
    rejected = build(evidence, mid)
    assert not rejected['validation_passed']
    assert any(c['name'].endswith('player-7-TAP') and not c['passed'] for c in rejected['checks'])


def test_historical_contract_uses_a_verified_cross_season_index_without_relaxing_match_codes():
    evidence, setup = master_fixture()
    evidence['player_profiles'] = {'0000000001': {'name': 'Retired'}}
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': 'E-OLD', 'leagueId': 'EPL', 'from': '2000-01-01', 'to': '2001-01-01'}]}
    evidence['ai_samples']['code'].append({'data': {'TCODE': 'E-OLD', 'PlSeason': '2020-2021', 'IDX_NAME': 'OLDX'}})
    before = deepcopy(evidence)
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert docs(report, 'Player')[0]['IDX_CODE'] == 'OLDX'
    assert not docs(report, 'playerDB')
    assert evidence == before
    with pytest.raises(ValueError, match='common team code'):
        delivery.resolve_team_code(evidence['ai_samples']['code'], '2023-2024', 'E-OLD')
    evidence['ai_samples']['code'].append({'data': {'TCODE': 'E-OLD', 'PlSeason': '2021-2022', 'IDX_NAME': 'OTHER'}})
    assert not delivery.generate_masters(evidence, [], [], {}, setup, 'all')['validation_passed']


def test_existing_contract_alias_is_bound_by_team_and_start_instead_of_shirt_number():
    evidence, setup = master_fixture()
    pid = '0000000001'
    evidence['player_contracts'] = {pid: [{'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023-01-01', 'no': 38}]}
    evidence['target_existing']['Player'] = [{'id': 'old', 'data': {
        'PlSeason': '2023-2024', 'p_id': 1, 'l_code': 'EPL', 't_code': 'E-H',
        'pt_begin': '2023.01.01', 'IDX_CODE': 'HX', 'p_id_old': 'E-H111'}}]
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert docs(report, 'Player')[0]['p_id_old'] == 'E-H111'
    assert docs(report, 'Player')[0]['pt_num'] == 38
    assert docs(report, 'playerDB')[0]['P-17'] == 'E-H111'
    evidence['player_contracts'][pid][0]['from'] = '2023-01-02'
    assert docs(delivery.generate_masters(evidence, [], [], {}, setup, 'all'), 'Player')[0]['p_id_old'] == ''


@pytest.mark.parametrize('bundle', ['F-PS04,E-H111,USA121', 'E-H', 'E-OLD11,ENG117'])
def test_verified_registration_alias_preserves_the_existing_multi_club_national_bundle(bundle):
    evidence, setup = master_fixture()
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023-01-01', 'no': 38}]}
    evidence['target_existing']['Player'] = [{'id': 'old', 'data': {
        'PlSeason': '2023-2024', 'p_id': 1, 'l_code': 'EPL', 't_code': 'E-H',
        'pt_begin': '2023.01.01', 'IDX_CODE': 'HX', 'p_id_old': bundle}}]
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert docs(report, 'Player')[0]['p_id_old'] == bundle
    assert docs(report, 'playerDB')[0]['P-17'] == bundle


def test_player_db_abbreviation_is_not_the_player_index_and_open_dates_are_explicit():
    evidence, setup = master_fixture()
    evidence['ai_samples']['code'][0]['data']['구단(약자)'] = 'HOM'
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert docs(report, 'Player')[0]['IDX_CODE'] == 'HX'
    assert docs(report, 'playerDB')[0]['P-8'] == 'HOM'
    assert docs(report, 'playerDB')[0]['P-14'] == '0000.00.00'
    assert docs(report, 'playerDB')[0]['P-15'] == '9999.99.99'


def test_registration_namespaces_can_differ_from_chart_team_codes():
    evidence, setup = master_fixture()
    evidence['target_existing']['Player'] = [{'id': 'old', 'data': {
        'PlSeason': '2023-2024', 'p_id': 1, 'l_code': 'EPL', 't_code': 'E-H',
        'pt_begin': '0000.00.00', 'IDX_CODE': 'LEGACYX'}}]
    evidence['target_existing']['playerDB'] = [{'id': 'old-db', 'data': {
        'P-6': 2324, 'P-1': 1, 'P-7': 'E-H', 'P-8': 'LEG'}}]
    evidence['ai_samples']['code'][0]['data']['구단(약자)'] = 'HOM'
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert docs(report, 'Player')[0]['IDX_CODE'] == 'LEGACYX'
    assert docs(report, 'playerDB')[0]['P-8'] == 'LEG'
    assert delivery.resolve_team_code(evidence['ai_samples']['code'], '2023-2024', 'E-H')['IDX_CODE'] == 'HX'


def test_a_future_transfer_does_not_create_a_season_registration():
    evidence, setup = master_fixture()
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2026-01-01'}]}
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert not docs(report, 'playerDB')


def test_retired_history_is_preserved_without_creating_an_active_registration():
    evidence, setup = master_fixture()
    evidence['player_profiles']['0000000001'].pop('currentTeamId')
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2000-01-01', 'to': '2001-01-01'}]}
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert len(docs(report, 'Player')) == 1
    assert not docs(report, 'playerDB')


def test_explicit_rating_build_rejects_incorrect_og_metadata_before_any_request(monkeypatch):
    record = SimpleNamespace(half='H1', halfSeconds=20, seq=0, act='S', res='GOAL', area=2,
        playerId='OWN', shootPosX=0, shootPosY=0, shootDspRange=None, isShot=None,
        createdBy='legacy-import', createdAt=datetime(2026, 1, 1, tzinfo=timezone.utc),
        legacyPathId='own', legacyPathType='STP', legacyPathTtp=False,
        legacyKpiFlags={'goal': True}, bapReason=None)
    source = SimpleNamespace(records=[('own', record)], recording=SimpleNamespace(
        kpi=SimpleNamespace(model_dump=lambda **kwargs: {'GOAL': 1, 'OG': 0, 'SHOT': 0, 'SSR': 0}),
        kpiVersion=1, ratingBasedOn=1, teamRating={'jmx': 80}))
    data = SimpleNamespace(read_match_kpi_source=lambda *args: source)
    monkeypatch.setattr(BuildMatchRating, '_request_rating', staticmethod(lambda body: pytest.fail('Unexpected rating request')))
    with pytest.raises(BackendError) as rejected:
        BuildMatchRating(data).build('match', 'H')
    assert rejected.value.code == 'rating_kpi_definition_mismatch'


def test_legacy_own_goal_baseline_is_recognized_but_arbitrary_ssr_drift_is_rejected():
    raw = RecordingKpi(**{k: 0 for k in RecordingKpi.model_fields}).model_copy(
        update={'GOAL': 2, 'OG': 1, 'SHOT': 10, 'SSR': .1})
    imported = raw.model_copy(update={'OG': 0, 'SSR': .1})
    assert _team_differences(imported, raw) == {}
    assert 'SSR' in _team_differences(imported.model_copy(update={'SSR': .12}), raw)
    assert 'GOAL' in _team_differences(imported.model_copy(update={'GOAL': 3}), raw)
    assert 'SSR' in _team_differences(imported, raw.model_copy(update={'SSR': .15}))


def test_registration_reference_guard_rejects_changed_aliases_before_send():
    source = object.__new__(delivery.SourceCapture)
    source.target = object()
    row = {'id': 'old', 'data': {'PlSeason': '2024-2025', 'p_id': 1, 'p_id_old': 'E-H10'}}
    baseline = delivery.registration_reference_values([row], '2024-2025')
    source.rows = lambda *args, **kwargs: [dict(row, data=dict(row['data'], p_id_old='E-H11'))]
    with pytest.raises(BackendError, match='Registration identity references changed'):
        source.assert_fresh({'documents': {}, 'queries': [],
                             'registration_references': {'season': '2024-2025', 'values': baseline}})


def test_historical_membership_has_a_bounded_version_guarded_fallback_without_a_group_index():
    from google.api_core.exceptions import FailedPrecondition
    def missing(**kwargs):
        raise FailedPrecondition('query requires an index')
    snaps = [SimpleNamespace(reference=SimpleNamespace(path='players/' + pid + '/contracts/one'),
                             update_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
                             to_dict=lambda league=league: {'leagueId': league}, exists=True)
             for pid, league in [('one', 'EPL'), ('two', 'K1')]]
    limits = []
    fallback = SimpleNamespace(limit=lambda n: (limits.append(n) or SimpleNamespace(stream=lambda **kwargs: snaps)))
    group = SimpleNamespace(where=lambda **kwargs: SimpleNamespace(limit=lambda n: SimpleNamespace(stream=missing)),
                            select=lambda fields: fallback)
    source = object.__new__(delivery.SourceCapture)
    source.did = SimpleNamespace(collection_group=lambda name: group)
    source.queries = []
    assert source.historical_league_players('EPL') == {'one'}
    assert limits == [50001]
    guard = source.queries[0]
    assert guard['filters'] == [] and not guard['membership_only']
    assert len(guard['versions']) == 2 and all(guard['versions'].values())


def test_source_version_is_identical_for_protobuf_and_datetime_sdk_results():
    from google.protobuf.timestamp_pb2 import Timestamp
    from google.api_core.datetime_helpers import DatetimeWithNanoseconds
    stamp = Timestamp(seconds=1770000000, nanos=123456789)
    dt = DatetimeWithNanoseconds.from_timestamp_pb(stamp)
    a = SimpleNamespace(exists=True, update_time=stamp)
    b = SimpleNamespace(exists=True, update_time=dt)
    assert delivery.SourceCapture.version(a) == delivery.SourceCapture.version(b)
    stamp.nanos += 1
    assert delivery.SourceCapture.version(a) != delivery.SourceCapture.version(b)


@pytest.mark.parametrize('team,index', [
    ('E-HU', 'HUDX'), ('E-CA', 'CARX'), ('S-BA', 'S-BA'),
    ('S-GI', 'S-GI'), ('S-VI', 'S-VI'), ('S-BE', 'S-BE'), ('S-OV', 'S-OV'),
])
def test_historical_player_indexes_are_reference_only_and_do_not_expand_write_scope(team, index):
    evidence, setup = master_fixture()
    evidence['player_profiles'] = {'0000000001': {'name': 'Retired'}}
    evidence['player_contracts'] = {'0000000001': [
        {'teamId': team, 'leagueId': 'EPL', 'from': '2000-01-01', 'to': '2001-01-01'}]}
    evidence['historical_team_indexes'] = {team: [index]}
    before = deepcopy(evidence)
    report = delivery.generate_masters(evidence, [], [], {}, setup, 'all')
    assert report['validation_passed'], report['errors']
    assert docs(report, 'Player')[0]['IDX_CODE'] == index
    assert docs(report, 'Player')[0]['PlSeason'] == '2023-2024'
    assert not docs(report, 'playerDB')
    assert evidence == before
    with pytest.raises(ValueError, match='common team code'):
        delivery.resolve_team_code(evidence['ai_samples']['code'], '2023-2024', team)
    evidence['historical_team_indexes'][team].append('CONFLICT')
    assert not delivery.generate_masters(evidence, [], [], {}, setup, 'all')['validation_passed']


def test_historical_team_index_capture_uses_bounded_team_queries_only():
    source = object.__new__(delivery.SourceCapture)
    source.target = object()
    calls = []
    def rows(client, path, filters, **kwargs):
        calls.append((path, filters, kwargs))
        assert client is source.target and path == 'Player'
        return [{'id': str(n), 'data': {'t_code': team, 'IDX_CODE': team+'X',
                                      'PlSeason': '2026-2027'}}
                for n, team in enumerate(filters[0][2])]
    source.rows = rows
    teams = [f'T{n}' for n in range(31)]
    result = source.historical_team_indexes(teams)
    assert result == {team: [team+'X'] for team in teams}
    assert len(calls) == 2
    assert all(call[1][0][:2] == ('t_code', 'in') and call[2]['bound'] == 20000 for call in calls)
    source.rows = lambda *args, **kwargs: pytest.fail('Empty team list must not query Player')
    assert source.historical_team_indexes([]) == {}


def test_historical_team_index_guard_rejects_mapping_changes_before_send():
    source = object.__new__(delivery.SourceCapture)
    source.historical_team_indexes = lambda teams: {'E-HU': ['HUDX']}
    guards = {'documents': {}, 'queries': [], 'historical_team_indexes': {
        'team_ids': ['E-HU'], 'values': {'E-HU': ['HUDX']}}}
    source.assert_fresh(guards)
    source.historical_team_indexes = lambda teams: {'E-HU': ['CHANGED']}
    with pytest.raises(BackendError, match='Historical team index references changed'):
        source.assert_fresh(guards)


@pytest.mark.parametrize('mode,chunks', [('matches', 1), ('matches', 3), ('masters', 1), ('aggregates', 1), ('all', 1), ('latest', 1)])
def test_public_progress_covers_capture_validation_and_send_without_reset(service, mode, chunks):
    svc, source, writer, _ = service
    writer.fail_two = False
    timeline = []
    source.set_progress_callback = lambda callback: setattr(source, 'progress_callback', callback)
    original_capture = source.capture
    original_send = writer.send
    def capture(scope, slot):
        for value in (0, 20, 50, 100):
            source.progress_callback(value)
            timeline.append(svc.public_status('operator')['percent'])
        return original_capture(scope, slot)
    def fresh(guards):
        for value in (0, 50, 100):
            source.progress_callback(value)
            timeline.append(svc.public_status('operator')['percent'])
    def send(doc, preview):
        timeline.append(svc.public_status('operator')['percent'])
        return original_send(doc, preview)
    source.capture = capture
    source.assert_fresh = fresh
    source.split_scopes = lambda scope: [scope] * chunks
    writer.send = send
    svc.send_scope({'seasonId': '20232024', 'mode': mode}, 'operator')
    status = svc.public_status('operator')
    timeline.append(status['percent'])
    assert status['status'] == 'complete', status
    assert timeline == sorted(timeline), timeline
    assert timeline[0] == 0 and timeline[-1] == 100
    assert any(0 < value < 40 for value in timeline)
    assert any(40 <= value < 50 for value in timeline)
    assert any(50 <= value < 99 for value in timeline)
    assert all(value < 100 for value in timeline[:-1])


def test_progress_preserves_manifest_and_only_success_reaches_100(service):
    svc, source, _, _ = service
    preview = svc.preview({'seasonId': '20232024'}, 'operator')
    assert svc.public_status('operator')['percent'] == 100
    report_before = deepcopy(svc.store.job(preview, 'operator')['meta']['report'])
    svc.store.record_progress(preview, 90)
    svc.store.record_progress(preview, 10)
    meta = svc.store.job(preview, 'operator')['meta']
    assert meta['progress']['percent'] == 90
    assert meta['report'] == report_before
    svc.send_scope({'seasonId': '20232024'}, 'operator')
    partial = svc.public_status('operator')
    assert partial['status'] == 'fail' and partial['percent'] == 99
    source.passed = False
    svc.send_scope({'seasonId': '20242025'}, 'operator')
    invalid = svc.public_status('operator')
    assert invalid['status'] == 'fail' and invalid['percent'] < 100


def test_progress_does_not_regress_when_send_must_revalidate(service):
    svc, _, _, _ = service
    scope = {'seasonId': '20232024', 'mode': 'all'}
    preview = svc.preview(scope, 'operator')
    operation, _ = svc.store.create('delivery', scope, 'operator')
    send, _ = svc.store.create('send', scope, 'operator', preview_id=preview, public=False)
    svc.store.set_job(operation, 'running', meta={'phase': 'send', 'previewId': preview, 'sendId': send})
    svc.store.record_progress(send, 10)
    assert svc.public_status('operator')['percent'] == 55
    meta = svc.store.job(preview, 'operator')['meta']
    meta['progress'] = {'percent': 20}
    svc.store.set_job(preview, 'running', meta=meta)
    svc.store.set_job(operation, 'running', meta={'phase': 'preview', 'previewId': preview})
    assert svc.public_status('operator')['percent'] == 55
    svc.store.set_job(operation, 'failed')
    assert svc.public_status('operator')['percent'] == 55


def test_masters_never_generate_or_require_aggregate_ratings(monkeypatch):
    evidence, setup = master_fixture()
    items, _, _ = aggregate_fixture()
    items[0]['recording']['teamRating'] = None
    monkeypatch.setattr(delivery, 'build_aggregates', lambda *args, **kwargs: pytest.fail('Masters called aggregate builder'))
    report = delivery.generate_masters(evidence, [], items, {}, setup, 'masters')
    assert report['validation_passed'], report['errors']
    assert {d['collection'] for d in report['documents']} == {'Player', 'playerDB'}
    assert report['aggregate_status'] is None and not report['blocked_groups']


def test_aggregates_ignore_unrelated_player_and_coach_errors_and_support_latest():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    evidence = {'did_matches': fixtures, 'ai_samples': {'code': codes}, 'target_existing': {},
                'player_profiles': {'bad-player': {'name': None}}, 'teams': {}, 'coach_contracts': []}
    setup = {'documents': [{'collection': 'code', 'document_id': 'common-code',
             'shared_fields': list(codes[0]['data']), 'data': dict(codes[0]['data'], uid='common-code')}], 'new_season': False}
    report = delivery.generate_masters(evidence, fixtures, items, slots, setup, 'aggregates')
    assert report['validation_passed'], report['errors']
    assert {d['collection'] for d in report['documents']} == set(delivery.AGGREGATES) | {'code'}
    for d in report['documents']:
        evidence['target_existing'].setdefault(d['collection'], []).append({'id': d['document_id'], 'data': d['data']})
    unchanged = delivery.generate_masters(evidence, fixtures, items, slots, setup, 'aggregates', latest=True)
    assert unchanged['validation_passed'] and not unchanged['documents']


@pytest.mark.parametrize('mode,collection', [('matches', 'TACTIC'), ('masters', 'Player'), ('aggregates', 'rAVG')])
def test_latest_option_is_independent_of_the_three_delivery_groups(mode, collection):
    data = {'PlSeason': '2023-2024', 'p_id': 1, 't_code': 'E-H', 'IDX_CODE': 'HX', 'Round': 1}
    doc = {'collection': collection, 'document_id': 'existing', 'data': data}
    existing = {collection: [{'id': 'existing', 'data': data}]}
    full = delivery.finish_delivery([doc], [], [], existing, mode)
    changed = delivery.finish_delivery([doc], [], [], existing, mode, latest=True)
    assert full['validation_passed'] and len(full['documents']) == 1
    assert changed['validation_passed'] and not changed['documents']
    delivery.retain_changed_documents(full, existing)
    assert not full['documents']


@pytest.mark.parametrize('published_later', [False, True])
def test_aggregate_capture_scopes_rounds_and_carries_existing_later_totals(tmp_path, published_later, monkeypatch):
    items, codes, slots = aggregate_fixture()
    second = deepcopy(items)
    for item in second:
        item['match_id'] += '-r2'
        item['match'].update(round=2, date='2024.08.19')
        item['recording']['teamRating']['jmx'] += 10
    all_items = items + second
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in all_items if i['side'] == 'H']
    prior = delivery.build_aggregates(all_items, codes, slots)
    assert prior['complete'], prior['errors']
    existing = {}
    if published_later:
        for d in prior['documents']:
            existing.setdefault(d['collection'], []).append({'id': d['document_id'], 'data': d['data']})
    source = object.__new__(delivery.SourceCapture)
    source.documents = {}; source.queries = []
    heads = {f'matches/{i["match_id"]}/recordings/{i["side"]}': i['recording'] for i in all_items}
    def get_all(refs, **kwargs):
        return [SimpleNamespace(reference=ref, exists=True,
                                update_time=SimpleNamespace(isoformat=lambda: 'v1'),
                                to_dict=lambda path=ref.path: heads[path]) for ref in refs]
    source.did = SimpleNamespace(document=lambda path: SimpleNamespace(path=path), get_all=get_all)
    source.target = object()
    def rows(client, path, filters=(), **kwargs):
        assert path not in ('Player', 'playerDB', 'Manager', 'players', 'coachContracts', 'coaches')
        if client is source.did:
            assert path == 'matches'
            return fixtures
        if path == 'code':
            return existing.get('code') or [{'id': str(n), **r} for n, r in enumerate(codes)]
        return existing.get(path, [])
    source.rows = rows
    source.get_many = lambda paths: capture_batch_documents(
        source, paths, lambda rest: {p: {'nameKr': p.split('/')[-1]} for p in rest})
    slot_path = tmp_path / 'slots.json'
    slot_path.write_text(json.dumps(slots), encoding='utf-8')
    scope = {'seasonId': '20242025', 'mode': 'aggregates', 'roundFrom': 1, 'roundTo': 1}
    assert source.split_scopes(scope) == [scope]
    finish = delivery.finish_delivery
    prepared = []
    def record_prepared(documents, *args, **kwargs):
        prepared.append(len(documents))
        return finish(documents, *args, **kwargs)
    monkeypatch.setattr(delivery, 'finish_delivery', record_prepared)
    report, guards = source.capture(scope, slot_path)
    assert report['validation_passed'], report['errors']
    assert {d['collection'] for d in report['documents']} == set(delivery.AGGREGATES) | {'code'}
    assert {d['Round'] for d in docs(report, 'rAVG')} == ({1, 2} if published_later else {1})
    assert {d['gm_round'] for d in docs(report, 'pMST')} == {1}
    assert {d['Round'] for d in docs(report, 'mMST')} == {1}
    assert len(source.documents) == (40 if published_later else 20)
    assert 'registration_references' not in guards
    assert prepared == [len(report['documents'])]

    for doc in report['documents']:
        rows = existing.setdefault(doc['collection'], [])
        rows[:] = [row for row in rows if row['id'] != doc['document_id']]
        rows.append({'id': doc['document_id'], 'data': doc['data']})
    unchanged, _ = source.capture({**scope, 'latest': True}, slot_path)
    assert unchanged['validation_passed'], unchanged['errors']
    assert unchanged['documents'] == []
    assert unchanged['summary']['unchangedDocuments'] == len(report['documents']) - len(docs(report, 'code'))
    assert prepared == [len(report['documents']), len(report['documents']) - len(docs(report, 'code'))]


def test_latest_round_aggregates_publish_complete_matches_and_keep_published_history(tmp_path):
    items, codes, slots = aggregate_fixture()
    earlier = build_aggregates(items, codes, slots)
    existing = {}
    for doc in earlier['documents']:
        existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': doc['data']})
    existing['dMST'] = [{'id': 'historical-detail', 'data': {'gm_round': 1, 't_code': 'T20'}}]
    selected = deepcopy(items[:6])
    for item in selected:
        item['match_id'] += '-r2'
        item['match']['round'] = 2
    selected[-1]['recording'] = {}
    # Historical aggregate documents exist but their DID RAW is not complete.
    source_items = items[:2] + selected
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in source_items if i['side'] == 'H']
    heads = {f'matches/{i["match_id"]}/recordings/{i["side"]}': i['recording'] for i in source_items}
    source = object.__new__(delivery.SourceCapture)
    source.documents = {}; source.queries = []
    source.did = SimpleNamespace(
        document=lambda path: SimpleNamespace(path=path),
        get_all=lambda refs, **opts: [
            SimpleNamespace(reference=ref, exists=bool(heads[ref.path]),
                            update_time=SimpleNamespace(isoformat=lambda: 'v1'),
                            to_dict=lambda path=ref.path: heads[path]) for ref in refs
        ],
    )
    source.target = object()
    source.rows = lambda client, path, *args, **kwargs: (
        fixtures if client is source.did else
        (existing.get('code') or [{'id': str(n), **r} for n, r in enumerate(codes)]) if path == 'code' else
        existing.get(path, [])
    )
    source.get_many = lambda paths: capture_batch_documents(source, paths)
    slot_path = tmp_path / 'slots.json'
    slot_path.write_text(json.dumps(slots), encoding='utf-8')
    scope = {'seasonId': '20242025', 'mode': 'aggregates', 'roundFrom': 2, 'roundTo': 2, 'latest': True}
    report, _ = source.capture(scope, slot_path)
    assert report['validation_passed'], report['errors']
    assert report['aggregate_status'] == 'ready'
    assert report['summary']['matches'] == 2
    assert report['summary']['aggregationScope'] == 'round_only'
    assert report['skippedMatches'] == [{
        'gmId': selected[-1]['match_id'], 'round': 2, 'reason': 'recording_not_final',
        'incompleteSides': ['A'], 'incompleteTeamIds': ['T06'],
    }]
    assert {d['t_code'] for d in docs(report, 'pMST')} == {'T01', 'T02', 'T03', 'T04'}
    assert len(docs(report, 'mMST')) == 2
    assert not docs(report, 'sAVG')
    assert all(d['data'].get('Round', d['data'].get('gm_round')) == 2 for d in report['documents'] if d['collection'] != 'code')
    assert 'M-AVG' not in docs(report, 'rAVG')[0]
    assert 'R-AVG' not in docs(report, 'cAVG')[0]
    assert not any(key.startswith(('WTT', 'WRK', 'RRK')) for key in docs(report, 'rank')[0])

    for doc in report['documents']:
        existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    repeated, _ = source.capture(scope, slot_path)
    assert repeated['validation_passed'], repeated['errors']
    assert not repeated['documents']
    existing['rAVG'][-1]['data'].pop('didAggregationScope')
    conflict, _ = source.capture(scope, slot_path)
    assert not conflict['validation_passed']
    assert not conflict['documents']


def test_round_defaults_use_published_identities_and_force_only_pending_documents():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': item['match_id'], 'data': item['match']} for item in items if item['side'] == 'H']
    for fixture in fixtures:
        fixture['data']['round'] = 13
    mapping = slots['seasonSlotMappings']['2024-2025']['cavgSlotToCodeTeamCodeMapping']
    seeded = delivery.round_default_documents(fixtures, codes, mapping, {}, rank_slots=mapping)
    assert len(seeded) == 213
    assert {doc['collection'] for doc in seeded} == delivery.DEFAULT_COLLECTIONS
    for collection in ('dMST', 'pMST'):
        rows = [doc['data'] for doc in seeded if doc['collection'] == collection]
        assert {row['Match'] for row in rows} == set(range(1, 21))
        for row in rows:
            pos = row['Match']
            assert row['Season'] == 2425
            assert row['S-Round'] == 24251300 + pos
            assert row['M_No1'] == 24250240 + pos
            assert row['M_No2'] == 1300 + pos
            code = delivery.resolve_team_code(codes, '2024-2025', row['t_code'])
            assert row['T-code'] == code['No']
            assert row['T-Round'] == code['No'] + 13
            assert row['M-Code'] == 24250000 + code['No'] + 13
            if collection == 'dMST':
                assert row['T-code2'] == row['T-Round'] and row['T-code3'] == 0
            else:
                assert row['ROUND2'] == 13 and row['M_No3'] == row['M_No2']
    finished = delivery.finish_delivery(seeded, [], [], {}, 'default', len(fixtures), latest=True)
    assert docs(finished, 'multiSheet_JMX')[0]['JMX-H1-0-5'] == '\\N'
    r_avg = next(doc['data'] for doc in seeded if doc['collection'] == 'rAVG')
    assert r_avg['MH3_NM'] == 'IDX5' and r_avg['MA10-IDX'] == 40
    c_avg = next(doc['data'] for doc in seeded if doc['collection'] == 'cAVG')
    assert all(c_avg[f'C{n}-AVG'] == 40.0 for n in range(1, 21))
    existing = {}
    for doc in seeded:
        existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': dict(doc['data'])})
    actual = existing['dMST'][0]['data']
    actual.pop('didUnplayed')
    actual.update(JMX=75, WDL='W')
    assert delivery.round_default_documents(fixtures, codes, mapping, existing, rank_slots=mapping)[-1]['collection'] == 'rank'
    forced = delivery.round_default_documents(fixtures, codes, mapping, existing, rank_slots=mapping, force=True)
    assert not any(doc['document_id'] == existing['dMST'][0]['id'] for doc in forced)
    assert actual['JMX'] == 75
    pending = existing['dMST'][1]
    for field in ('Season', 'S-Round', 'M-Code', 'M_No1', 'M_No2', 'T-code', 'T-Round'):
        pending['data'].pop(field)
    repaired = delivery.round_default_documents(fixtures, codes, mapping, existing, rank_slots=mapping, force=True)
    repaired_row = next(doc['data'] for doc in repaired if doc['collection'] == 'dMST'
                        and doc['document_id'] == pending['id'])
    assert repaired_row['Season'] == 2425 and repaired_row['M_No1'] == 24250242
    actual['gm_id'] = 'different-fixture'
    with pytest.raises(BackendError, match='fixture identity conflicts'):
        delivery.round_default_documents(fixtures, codes, mapping, existing, rank_slots=mapping, force=True)


def test_seeded_round_aggregates_update_original_slots_and_keep_unplayed_documents():
    items, codes, slots = aggregate_fixture()
    for item in items:
        item['match']['round'] = 13
    fixtures = [{'id': item['match_id'], 'data': item['match']} for item in items if item['side'] == 'H']
    season_slots = slots['seasonSlotMappings']['2024-2025']['cavgSlotToCodeTeamCodeMapping']
    existing = {}
    for doc in delivery.round_default_documents(fixtures, codes, season_slots, {}, rank_slots=season_slots):
        existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': doc['data']})
    ready = items[:2] + items[4:6]
    ready_fixtures = [fixtures[0], fixtures[2]]
    report = delivery.generate_masters(
        {'did_matches': fixtures, 'source_recordings': [], 'target_existing': existing, 'ai_samples': {'code': codes}},
        fixtures, ready, slots, {'new_season': False, 'documents': []}, 'aggregates',
        selected_fixtures=ready_fixtures, round_only=True, fixture_numbers=delivery.round_fixture_numbers(fixtures),
    )
    assert report['validation_passed'], report['errors']
    ravg = docs(report, 'rAVG')[0]
    assert (ravg['MH1-IDX'], ravg['MH2-IDX'], ravg['MH3-IDX']) == (51, 40, 55)
    assert ravg['MA10_NM'] == 'IDX20'
    assert sum(ravg[f'M{side}{n}-IDX'] == 40 for side in ('H', 'A') for n in range(1, 11)) == 16
    cavg = docs(report, 'cAVG')[0]
    assert sum(cavg[f'C{n}-AVG'] == 40.0 for n in range(1, 21)) == 16
    assert {r['Match'] for r in docs(report, 'pMST')} == {1, 2, 5, 6}
    assert not any(r.get('didUnplayed') for r in docs(report, 'pMST') + [ravg, cavg])


def test_workbook_defaults_cover_all_five_collections_and_previous_standings():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    mapping = slots['seasonSlotMappings']['2024-2025']['cavgSlotToCodeTeamCodeMapping']
    first = {'documents': delivery.round_default_documents(fixtures, codes, mapping, {}, rank_slots=mapping)}
    ranks = docs(first, 'rank')[0]
    assert all(ranks[f'WRK{n}'] == ranks[f'WGR{n}'] == ranks[f'RRK{n}'] == 1 for n in range(1, 21))
    assert all(ranks[f'WDL{n}'] == ranks[f'WTT{n}'] == 1 and ranks[f'RAV{n}'] == 40 for n in range(1, 21))
    for row in docs(first, 'mMST'):
        assert row['H-FX'] == row['A-FX'] == row['HA-avg'] == 40
        assert row['H-DWL'] == row['A-DWL'] == 'D'
        assert row['H-TAP'] == row['A-DAP'] == row['6H-GOAL'] == 0
    for row in docs(first, 'pMST'):
        assert row['gi_score'] == 40 and row['DAP2'] == row['GOAL2'] == row['Goal'] == 0
    cavg, ravg = docs(first, 'cAVG')[0], docs(first, 'rAVG')[0]
    assert cavg['C-D'] == 20 and cavg['C-W'] == cavg['C-L'] == 0
    assert all(cavg[f'C{n}-AVG'] == 40 and cavg[f'C{n}-WDL'] == 1 and
               cavg[f'C{n}-S'] == cavg[f'C{n}-C'] == 0 for n in range(1, 21))
    assert all(ravg[f'M{n}-AVG'] == 40 for n in range(1, 11))
    for f in fixtures:
        f['data']['round'] = 2
    previous = {**ranks, 'WTT1': 3, 'WRK1': 2, 'WGR1': 1}
    second = {'documents': delivery.round_default_documents(fixtures, codes, mapping, {}, rank_slots=mapping, previous_rank=previous)}
    ranks = docs(second, 'rank')[0]
    assert ranks['WTT1'] == 4 and ranks['WRK1'] == 2 and ranks['WGR1'] == 1


def test_partial_aggregates_keep_all_team_defaults_and_update_later_round_points():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    second = deepcopy(fixtures)
    for f in second:
        f['id'] += '-r2'
        f['data']['round'] = 2
    mapping = slots['seasonSlotMappings']['2024-2025']['cavgSlotToCodeTeamCodeMapping']
    existing = {}
    for group in (fixtures, second):
        for doc in delivery.round_default_documents(group, codes, mapping, {}, rank_slots=mapping):
            existing.setdefault(doc['collection'], []).append({'id': doc['document_id'], 'data': doc['data']})
    existing['rank'][0]['data'].pop('didUnplayed')
    existing['rank'][0]['data'].update(Season=99, S_Avg=99, R_Rate=99)
    all_fixtures = fixtures + second
    evidence = {'did_matches': all_fixtures, 'source_recordings': [], 'target_existing': existing,
                'ai_samples': {'code': codes}}
    evidence['aggregate_history'] = existing
    evidence['target_existing'] = {
        col: [row for row in rows if row['data'].get('Round', row['data'].get('gm_round')) == 1]
        for col, rows in existing.items()
    }
    report = delivery.generate_masters(evidence, all_fixtures, items[:2], slots,
        {'new_season': False, 'documents': []}, 'aggregates', selected_fixtures=fixtures,
        round_only=True, fixture_numbers=delivery.round_fixture_numbers(all_fixtures))
    assert report['validation_passed'], report['errors']
    ranks = {r['Round']: r for r in docs(report, 'rank')}
    assert ranks[1]['Season'] == 51.5 and ranks[1]['S_Avg'] == 51.5
    assert ranks[1]['R_Rate'] == 0
    assert ranks[2]['Season'] == 20 and ranks[2]['S_Avg'] == 10
    assert ranks[2]['R_Rate'] == -0.288
    assert ranks[1]['WDL1'] == 3 and ranks[1]['WDL2'] == 0
    assert ranks[1]['WDL3'] == 1 and ranks[1]['RAV3'] == 40
    assert all(f'{field}{n}' in ranks[1] for field in ('WDL', 'WTT', 'WRK', 'WGR', 'RAV', 'RRK') for n in range(1, 21))
    assert ranks[2]['WTT1'] == 4 and ranks[2]['WTT2'] == 1 and ranks[2]['WTT3'] == 2
    assert ranks[2]['WRK1'] == ranks[1]['WRK1'] and ranks[2]['RRK1'] == 1
    later_rank = next(d for d in report['documents'] if d['collection'] == 'rank' and d['data']['Round'] == 2)
    assert later_rank['existed']
    assert later_rank['baseline']['Round']['exists']
    assert len(docs(report, 'mMST')) == 10 and len(docs(report, 'pMST')) == 20
    assert sum(r.get('didUnplayed', False) for r in docs(report, 'pMST')) == 18
    assert docs(report, 'rAVG')[0]['M-AVG'] == 51.5
    for doc in report['documents']:
        rows = existing.setdefault(doc['collection'], [])
        rows[:] = [row for row in rows if row['id'] != doc['document_id']]
        rows.append({'id': doc['document_id'], 'data': deepcopy(doc['data'])})
    repeated = delivery.generate_masters(evidence, all_fixtures, items[:2], slots,
        {'new_season': False, 'documents': []}, 'aggregates', selected_fixtures=fixtures,
        round_only=True, fixture_numbers=delivery.round_fixture_numbers(all_fixtures), latest=True)
    assert repeated['validation_passed'], repeated['errors']
    assert not repeated['documents']
    next_report = delivery.generate_masters(evidence, all_fixtures, items[2:4], slots,
        {'new_season': False, 'documents': []}, 'aggregates', selected_fixtures=fixtures,
        round_only=True, fixture_numbers=delivery.round_fixture_numbers(all_fixtures))
    assert next_report['validation_passed'], next_report['errors']
    first_rank = next(r for r in docs(next_report, 'rank') if r['Round'] == 1)
    assert first_rank['RAV1'] == 51 and first_rank['RAV3'] == 53 and first_rank['RAV5'] == 40


def test_aggregates_use_published_previous_points_when_older_team_rows_are_missing():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    second = deepcopy(items)
    for item in second:
        item['match_id'] += '-r2'
        item['match']['round'] = 2
    later = [{'id': i['match_id'], 'data': i['match']} for i in second if i['side'] == 'H']
    existing = {'rank': [{'id': 'published-first', 'data': {
        'PlSeason': '2024-2025', 'Round': 1,
        **{f'WTT{n}': n + 10 for n in range(1, 21)},
        **{f'RAV{n}': 50 + n for n in range(1, 21)},
    }}]}
    aggregate = build_aggregates(second[:2], codes, slots, round_only=True,
                                 fixture_numbers=delivery.round_fixture_numbers(later))
    delivery.complete_scheduled_aggregates(aggregate, fixtures + later, codes, slots, existing, second[:2])
    rank = next(r for r in docs(aggregate, 'rank') if r['Round'] == 2)
    assert rank['WTT1'] == 14 and rank['WTT2'] == 12 and rank['WTT3'] == 14


def test_published_team_code_history_is_read_as_slots_without_mutating_source():
    slots = {'seasonSlotMappings': {'2025-2026': {'rankSlotToCodeTeamCodeMapping': {
        str(n): {'rankSlot': n, 'codeTeamCode': code}
        for n, code in enumerate([15, 1, 2, 3, 4, 6, 8, 7, 9, 10, 27, 12, 11, 16, 17, 18, 21, 22, 24, 23], 1)
    }}}}
    original = {'WDL27': 3, 'WTT27': 15, 'WRK27': 8, 'WDL12': 1, 'WTT12': 10, 'WDL21': 0, 'WTT21': 5}
    before = deepcopy(original)
    normalized = delivery.normalize_rank_slots(original, slots, '2025-2026')
    assert normalized['WDL11'] == 3 and normalized['WTT11'] == 15 and normalized['WGR11'] == 3
    assert normalized['WDL12'] == 1 and normalized['WTT12'] == 10
    assert normalized['WDL17'] == 0 and normalized['WTT17'] == 5
    assert 'WTT27' not in normalized and original == before
    assert delivery.normalize_rank_slots(normalized, slots, '2025-2026') == normalized


def test_default_capture_fills_missing_history_from_confirmed_team_points(tmp_path):
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    for fixture in fixtures:
        fixture['data']['round'] = 13
    previous = {'id': 'round10', 'data': {'Round': 10, 'PlSeason': '2024-2025',
                **{f'WTT{n}': 20 for n in range(1, 21)}, 'WRK1': 8}}
    prior_rows = [{'id': 'win', 'data': {'gm_round': 11, 't_code': 'T01', 'GOAL': 3, 'Goal': 0}},
                  {'id': 'loss', 'data': {'gm_round': 12, 't_code': 'T01', 'GOAL': 0, 'Goal': 1}}]
    source = object.__new__(delivery.SourceCapture)
    source.did, source.target = object(), object()
    source.documents, source.queries = {}, []
    def rows(client, path, filters=(), **kwargs):
        if client is source.did:
            return fixtures
        if path == 'code':
            return [{'id': str(n), **row} for n, row in enumerate(codes)]
        if path == 'rank' and ('Round', '<', 13) in filters:
            return [previous]
        if path == 'pMST' and len(filters) == 1:
            return prior_rows
        return []
    source.rows = rows
    slot_path = tmp_path / 'slots.json'
    slot_path.write_text(json.dumps(slots), encoding='utf-8')
    report, _ = source.capture_defaults({'seasonId': '20242025', 'roundFrom': 13}, slot_path)
    assert report['validation_passed'], report['errors']
    rank = docs(report, 'rank')[0]
    assert rank['WTT1'] == 24 and rank['WTT2'] == 23
    assert rank['WRK1'] == 8 and rank['WGR1'] == 3


def test_default_route_queues_round_form_and_exposes_mode_in_status(service, monkeypatch):
    svc, *_ = service
    submitted = []
    svc.pool = SimpleNamespace(submit=lambda *args: submitted.append(args))
    monkeypatch.setattr(api_aifootballx, 'delivery_service', lambda: svc)
    app = FastAPI()
    app.include_router(api_aifootballx.router)
    app.dependency_overrides[api_aifootballx.delivery_operator] = lambda: CurrentUser(uid='operator', claims={})
    client = TestClient(app)
    response = client.post('/aifootballx/send/default', data={'season': '20262027', 'round': '13', 'force': 'true'})
    assert response.status_code == 202
    assert response.json()['scope'] == {'seasonId': '20262027', 'roundFrom': 13, 'roundTo': 13,
                                       'matchId': None, 'mode': 'default', 'force': True}
    assert client.get('/aifootballx/send/status').json()['mode'] == 'default'
    assert client.post('/aifootballx/send/default', data={'season': '20262027'}).status_code == 422
    assert len(submitted) == 1


def test_unified_all_expands_to_matches_and_aggregates_with_shared_latest_and_filters():
    source = object.__new__(delivery.SourceCapture)
    source.did = object()
    source.rows = lambda *args, **kwargs: [{'id': str(n), 'data': {'round': n}} for n in (1, 2, 3)]
    scope = {'seasonId': '20232024', 'mode': 'all', 'unified': True, 'latest': True,
             'roundFrom': 2, 'roundTo': 3, 'matchId': None}
    assert delivery.delivery_mode(scope) == 'all'
    scopes = source.split_scopes(scope)
    assert [s['mode'] for s in scopes] == ['matches', 'matches', 'aggregates']
    assert [s['roundFrom'] for s in scopes[:2]] == [2, 3]
    assert scopes[-1]['roundFrom'] == 2 and scopes[-1]['roundTo'] == 3
    assert all(s['latest'] for s in scopes)


@pytest.mark.parametrize('invalid_group', [None, 'matches', 'aggregates', 'source-change'])
def test_unified_all_validates_every_group_before_any_writes(service, invalid_group, caplog):
    svc, source, writer, calls = service
    writer.fail_two = False
    scope = {'seasonId': '20232024', 'mode': 'all', 'unified': True, 'latest': False}
    source.split_scopes = lambda _: [{**scope, 'mode': mode} for mode in ('matches', 'aggregates')]
    captured = []
    def capture(group, slot):
        assert not calls
        mode = group['mode']
        captured.append(mode)
        passed = invalid_group != mode
        report = {'documents': [document(mode)], 'validation_passed': passed,
                  'summary': {'documents': 1, 'matches': 1, 'errors': int(not passed), 'failed_checks': 0},
                  'errors': [] if passed else [mode+' invalid'], 'checks': []}
        guard = {'documents': {'shared': 'v2' if invalid_group == 'source-change' and mode == 'aggregates' else 'v1'},
                 'queries': [], 'reference_code': {}, 'code_scope': {'teams': [mode]}, 'new_code': {}}
        return report, guard
    source.capture = capture
    with caplog.at_level('INFO', logger=delivery.__name__):
        operation_id = svc.send_scope(scope, 'operator')
    status = svc.public_status('operator')
    assert status['mode'] == 'all'
    assert captured == ['matches', 'aggregates']
    assert status['scope']['allScope'] == 'matches-aggregates-v1'
    if invalid_group:
        assert status['status'] in ('fail', 'error') and not calls
    else:
        assert status['status'] == 'complete' and status['percent'] == 100
        assert status['counts'] == {'success': 2}
        assert status['summary']['matches'] == 1
        assert calls == ['matches', 'aggregates']
        assert 'stage=capture_masters' not in caplog.text
        for stage in ('capture_matches', 'capture_aggregates', 'final_validation', 'send'):
            for event in ('start', 'end'):
                assert f'job_id={operation_id} stage={stage} event={event}' in caplog.text


def test_unified_guards_allow_only_planned_code_additions_across_groups():
    code = {'Code': 'E-H', 'PlSeason': '2023-2024', 'IDX_NAME': 'HX'}
    first = {'documents': {}, 'queries': [], 'delivery_groups': [
        {'reference_code': {}, 'code_scope': None, 'new_code': {'planned': code}}]}
    second = {'documents': {}, 'queries': [], 'delivery_groups': [
        {'reference_code': {}, 'code_scope': {'season': '2023-2024', 'teams': ['E-H']}, 'new_code': {}}]}
    combined = delivery.merge_guards(first, second)
    assert all(g['new_code'] == {'planned': code} for g in combined['delivery_groups'])
    source = object.__new__(delivery.SourceCapture)
    source.target = object()
    source.rows = lambda *args, **kwargs: [{'id': 'planned', 'data': code}]
    source.assert_fresh(combined)
    source.rows = lambda *args, **kwargs: [{'id': 'unexpected', 'data': code}]
    with pytest.raises(BackendError, match='Destination team code configuration changed'):
        source.assert_fresh(combined)
    conflicting = deepcopy(second)
    conflicting['delivery_groups'][0]['new_code'] = {'planned': {**code, 'IDX_NAME': 'OTHER'}}
    with pytest.raises(BackendError, match='Season code candidates changed'):
        delivery.merge_guards(first, conflicting)


@pytest.mark.parametrize('mode', ['masters', 'all'])
def test_coach_contract_selection_does_not_override_latest_option(mode):
    evidence, setup = master_fixture()
    fixtures = evidence['did_matches'][:1]
    evidence['coach_contracts'] = [{'data': {
        'teamId': team, 'coachId': str(number), 'coachName': 'Coach '+team,
        'coachNameEn': 'Coach '+team, 'from': '2023-07-01', 'to': None, 'status': 'MANAGER'}}
        for number, team in enumerate(('E-H', 'E-A'), 1)]
    first = delivery.generate_masters(evidence, fixtures, [], {}, setup, mode, latest=False)
    assert first['validation_passed'], first['errors']
    assert len(docs(first, 'Manager')) == 2
    for doc in first['documents']:
        evidence['target_existing'].setdefault(doc['collection'], []).append({
            'id': doc['document_id'], 'data': doc['data']})
    full = delivery.generate_masters(evidence, fixtures, [], {}, setup, mode, latest=False)
    changed = delivery.generate_masters(evidence, fixtures, [], {}, setup, mode, latest=True)
    assert full['validation_passed'] and changed['validation_passed']
    assert len(full['documents']) == len(first['documents'])
    assert full['summary']['unchangedDocuments'] == len(first['documents'])
    assert not changed['documents']
    evidence['player_profiles']['0000000001']['name'] = 'Changed'
    updated = delivery.generate_masters(evidence, fixtures, [], {}, setup, mode, latest=True)
    assert updated['validation_passed'], updated['errors']
    assert {d['collection'] for d in updated['documents']} == {'Player', 'playerDB'}


@pytest.fixture
def freshness_reads():
    from threading import Lock
    source = object.__new__(delivery.SourceCapture)
    state = SimpleNamespace(documents={}, queries={}, reads=[], hook=lambda: None)
    lock = Lock()

    def snapshot(path, version):
        return SimpleNamespace(id=path.rsplit('/', 1)[-1], reference=SimpleNamespace(path=path),
                               exists=version is not None,
                               update_time=SimpleNamespace(isoformat=lambda: version))

    def record(kind, paths):
        with lock:
            state.reads.append((kind, paths))
        state.hook()

    def get_all(refs, **kwargs):
        assert kwargs == {'timeout': 60, 'retry': None}
        record('documents', list(refs))
        return [snapshot(path, state.documents[path]) for path in reversed(refs)]

    class Query:
        def __init__(self, path): self.path = path
        def select(self, fields):
            assert fields == []
            return self
        def limit(self, bound):
            assert bound == 11
            return self
        def stream(self, **kwargs):
            assert kwargs == {'timeout': 60, 'retry': None}
            record('query', self.path)
            return [snapshot(self.path+'/'+ident, version)
                    for ident, version in state.queries[self.path].items()]

    source.did = SimpleNamespace(document=lambda path: path, get_all=get_all)
    source.query = lambda client, path, filters: Query(path)
    source.split_scopes = lambda scope: [scope]
    state.documents = {f'players/{n}': 'v1' for n in range(250)}
    state.queries = {f'records{n}': {'one': 'v1'} for n in range(5)}
    guards = {'documents': dict(state.documents), 'queries': [
        {'path': path, 'filters': [], 'bound': 10, 'versions': dict(versions)}
        for path, versions in state.queries.items()]}
    return source, guards, state


def test_freshness_reads_overlap_without_skipping_checks_or_threading_callbacks(freshness_reads):
    from threading import Barrier, get_ident
    source, guards, state = freshness_reads
    barrier = Barrier(4)
    state.hook = lambda: barrier.wait(timeout=5)
    caller = get_ident()
    progress = []
    def report(value):
        assert get_ident() == caller
        progress.append(value)
    source.set_progress_callback(report)
    source.assert_fresh(guards)
    assert len(state.reads) == 8
    read_documents = [path for kind, paths in state.reads if kind == 'documents' for path in paths]
    assert sorted(read_documents) == sorted(guards['documents'])
    assert sorted(paths for kind, paths in state.reads if kind == 'query') == sorted(state.queries)
    assert progress == sorted(progress) and progress[0] == 0 and progress[-1] == 100


@pytest.mark.parametrize('change', ['document-version', 'document-deleted', 'query-version',
                                   'query-added', 'query-deleted', 'read-error'])
@pytest.mark.parametrize('phase', ['preview', 'send'])
def test_parallel_freshness_failures_prevent_any_writes(service, freshness_reads, change, phase):
    svc, _, _, calls = service
    source, guards, state = freshness_reads
    source.capture = lambda *args: ({'documents': [document()], 'validation_passed': True,
        'summary': {'documents': 1}, 'checks': [], 'errors': []}, guards)
    svc.source_factory = lambda: source
    svc.writer_factory = lambda: pytest.fail('Failed verification must not construct a writer')
    if phase == 'send':
        preview = svc.preview({'seasonId': '20232024'}, 'operator')
        assert svc.store.job(preview, 'operator')['state'] == 'validated'
    if change == 'document-version': state.documents['players/249'] = 'v2'
    if change == 'document-deleted': state.documents['players/249'] = None
    if change == 'query-version': state.queries['records4']['one'] = 'v2'
    if change == 'query-added': state.queries['records4']['new'] = 'v1'
    if change == 'query-deleted': state.queries['records4'].clear()
    if change == 'read-error':
        def unavailable(): raise RuntimeError('simulated read failure')
        state.hook = unavailable
    if phase == 'preview':
        job = svc.preview({'seasonId': '20232024'}, 'operator')
    else:
        job = svc.send(preview, 'operator', 'key')
    result = svc.store.job(job, 'operator')
    assert result['state'] == 'failed'
    assert result['error'] == ('aifootballx_RuntimeError' if change == 'read-error'
                               else 'aifootballx_source_changed')
    assert not calls


def test_parallel_freshness_finishes_all_checks_before_constructing_writer(service, freshness_reads):
    svc, _, writer, calls = service
    source, guards, state = freshness_reads
    source.capture = lambda *args: ({'documents': [document()], 'validation_passed': True,
        'summary': {'documents': 1}, 'checks': [], 'errors': []}, guards)
    svc.source_factory = lambda: source
    def make_writer():
        assert len(state.reads) == 16  # Eight checks at preview, eight before writing.
        return writer
    svc.writer_factory = make_writer
    svc.send_scope({'seasonId': '20232024', 'mode': 'matches'}, 'operator')
    status = svc.public_status('operator')
    assert status['status'] == 'complete' and status['counts'] == {'success': 1}
    assert calls == ['one']


@pytest.fixture
def imported_raw_fixture():
    evidence, mid = preview_fixture()
    item = evidence['source_recordings'][0]
    pid = '0000000007'
    for row in item['children']['records']:
        row['data'].update(playerId=pid, legacyPathId='linked-path', legacyPathType='DTP',
            legacyPathTtp=True, legacyKpiFlags={'tap': True, 'dap': True,
                'shot': row['id'] == 'shot', 'goal': row['id'] == 'shot', 'dtm': row['id'] == 'pass'})
    calculated = calculate_kpis(delivery.source_records(item))
    item['recording'].update(legacyGiId='sql-import', kpi={**calculated.team_kpi,
        'TTP': calculated.team_kpi['TTP'] + 31, 'DTP': calculated.team_kpi['DTP'] + 3})
    item['recording']['teamRating'].update(apx=calculated.team_kpi['DAP']/4,
        tpx=calculated.team_kpi['DTP']/12*100)
    item['recording']['lineup'][pid] = {'type': 'START', 'pos': 'MF'}
    item['children']['playerStats'] = [{'id': pid, 'data': {
        **{key: value+7 for key, value in calculated.player_kpis[pid].items()},
        'ratingBasedOn': 1, 'apx': 70, 'tpx': 60, 'fpx': 50, 'jmx': 10}}]
    # Orphaned historical path summaries are never synthetic RAW input.
    item['children']['paths'] = [{'id': 'orphan', 'data': {'ptype': 'DTP', 'ttp': True, 'recordIds': []}}]
    evidence['player_profiles'][pid] = {'name': 'Player'}
    evidence['player_contracts'][pid] = [{'teamId': 'E-H', 'leagueId': 'EPL', 'from': '2023-01-01'}]
    return evidence, mid, item, calculated


@pytest.mark.parametrize('delta', [3, 17, 99])
def test_imported_raw_drives_details_players_and_aggregates_without_match_exceptions(imported_raw_fixture, delta):
    evidence, mid, item, calculated = imported_raw_fixture
    item['recording']['kpi']['DTP'] = calculated.team_kpi['DTP'] + delta
    before = deepcopy(evidence)
    report = build(evidence, mid)
    assert report['validation_passed'], report['errors']
    dmst = next(d['data'] for d in report['documents'] if d['collection']=='dMST' and d['data']['H-A']=='H')
    assert dmst['DTP'] == calculated.team_kpi['DTP'] and dmst['TTP'] == calculated.team_kpi['TTP']
    wide = next(d['data'] for d in report['documents'] if d['collection']=='multiSheet_ALL' and d['data']['team_type']=='HOME')
    assert sum(value for key, value in wide.items() if key.startswith('DTP-')) == dmst['DTP']
    vibe = next(d['data'] for d in report['documents'] if d['collection']=='vibePlayer')
    raw_player = calculated.player_kpis['0000000007']
    assert vibe['P-DAP'] == raw_player['DAP']
    assert vibe['P-DTP'] == raw_player['DTM'] + raw_player['DTA']
    assert vibe['P-BAP'] == raw_player['DTB']
    assert any(c.get('raw_authoritative') and c.get('actual_passed') is False for c in report['checks'])
    aggregate_items = [{'match_id':mid,'side':'H','match':item['match'],'recording':item['recording']}]
    corrected = delivery.reviewed_aggregate_items(evidence, aggregate_items)
    assert corrected[0]['recording']['kpi'] == calculated.team_kpi
    assert evidence == before
    # Saved ratings still have to agree with the RAW-based inputs.
    item['recording']['teamRating']['tpx'] += 4
    assert not build(evidence, mid)['validation_passed']


def test_rating_and_delivery_share_imported_raw_team_and_player_inputs(imported_raw_fixture, monkeypatch):
    evidence, mid, item, calculated = imported_raw_fixture
    events = []
    for row in item['children']['records']:
        v = row['data']
        events.append((row['id'], SimpleNamespace(**v, shootPosX=None, shootPosY=None,
            shootDspRange=None, isShot=None, createdBy='legacy-import',
            createdAt=datetime(2026,1,1,tzinfo=timezone.utc), bapReason=None)))
    recording = SimpleNamespace(**{**item['recording'], 'kpi':SimpleNamespace(model_dump=lambda **kw:item['recording']['kpi']),
        'opponentTeamId':'E-A', 'halves':{}, 'ratingBasedOn':None})
    source = SimpleNamespace(records=events, recording=recording, fingerprint='raw-v1',
        match=SimpleNamespace(leagueId='EPL', seasonId='20232024', matchType='league', round=1))
    stats = {row['id']:row['data'] for row in item['children']['playerStats']}
    stats['bench'] = {'TTP': 99}  # Retain identity, but never recycle stale counts.
    requests, saves = [], []
    def request(body):
        requests.append(deepcopy(body))
        return {'teamRating':{'jmx':50,'jmxSeries':[50]*20,'apx':.5,'apxGrade':'F',
                'tpx':100/12,'tpxGrade':'F','fpx':20,'fpxGrade':'F'},'playerRatings':[],'jmxSeries1min':[50]*92}
    monkeypatch.setattr(BuildMatchRating,'_request_rating',staticmethod(request))
    data = SimpleNamespace(read_match_kpi_source=lambda *a:source, list_player_stats=lambda *a:stats,
        save_recording_rating=lambda *a,**kw:(saves.append(kw) or 0))
    before = deepcopy(item)
    BuildMatchRating(data).build(mid,'H')
    body = requests[0]
    assert body['teamKpi'] == calculated.team_kpi
    assert body['teamKpi5min'][-1]['DTP'] == calculated.team_kpi['DTP']
    players = {p['playerId']:p for p in body['playerKpis']}
    assert players['0000000007'] == {'playerId':'0000000007', **calculated.player_kpis['0000000007']}
    assert all(value==0 for key,value in players['bench'].items() if key!='playerId')
    assert item == before and saves[0]['input_fingerprint']
    # Missing final shot results must still block the external API call.
    events[-1][1].res = 'O'
    with pytest.raises(ValueError, match='result is missing'):
        BuildMatchRating(data).build(mid,'H')
    events[-1][1].res = 'GOAL'
    # The same stale baseline must still block new-input recordings.
    del recording.legacyGiId
    with pytest.raises(BackendError) as rejected:
        BuildMatchRating(data).build(mid,'H')
    assert rejected.value.code == 'rating_kpi_definition_mismatch'
    assert len(requests) == len(saves) == 1


@pytest.mark.parametrize('fault', ['missing-result', 'no-shot'])
def test_raw_authority_does_not_bypass_confirmed_dtp_for_details_or_aggregates(imported_raw_fixture, fault):
    evidence, mid, item, _ = imported_raw_fixture
    shot = item['children']['records'][-1]['data']
    shot['res'] = 'O'
    if fault == 'no-shot':
        shot['act'] = 'P'
        shot['legacyKpiFlags']['shot'] = False
    report = build(evidence, mid)
    assert not report['validation_passed']
    assert any('DTP' in error for error in report['errors'])
    items = [{'match_id':mid,'side':'H','match':item['match'],'recording':item['recording']}]
    with pytest.raises(ValueError, match='DTP'):
        delivery.reviewed_aggregate_items(evidence, items)


def test_aggregate_import_cannot_fall_back_to_stored_totals_without_raw(imported_raw_fixture):
    evidence, mid, item, _ = imported_raw_fixture
    items = [{'match_id':mid,'side':'H','match':item['match'],'recording':item['recording']}]
    evidence['source_recordings'] = []
    with pytest.raises(ValueError, match='Imported aggregate RAW is missing'):
        delivery.reviewed_aggregate_items(evidence, items)


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__]))



def permuted_rank_fixture():
    items, codes, slots = aggregate_fixture()
    block = slots['seasonSlotMappings']['2024-2025']
    for n, code in enumerate(codes, 1):
        code['data']['Team Code'] = n + 100
        block['cavgSlotToCodeTeamCodeMapping'][str(n)]['codeTeamCode'] = n + 100
    block['rankSlotToCodeTeamCodeMapping'] = {
        str(21 - n): {'rankSlot': 21 - n, 'codeTeamCode': 100 + n} for n in range(1, 21)}
    return items, codes, slots


def test_rank_outputs_use_independent_slots_for_all_six_families_and_keep_cavg():
    items, codes, slots = permuted_rank_fixture()
    generated = build_aggregates(items, codes, slots)
    rank = docs(generated, 'rank')[0]
    assert rank['RAV20'] == 51 and rank['RAV1'] == 70
    assert rank['WDL20'] == 3 and rank['WDL19'] == 0
    assert docs(generated, 'cAVG')[0]['C1-AVG'] == 51
    assert docs(generated, 'pMST')[0]['t_code'] == 'T01'
    for family in ('WDL', 'WTT', 'WRK', 'WGR', 'RAV', 'RRK'):
        assert {int(key[len(family):]) for key in rank if key.startswith(family)} == set(range(1, 21))
    assert rank['didRankFieldScheme'] == 'rank-slots-v1'
    checked = validate_aggregate_links(generated, items, codes, slots)
    assert checked['passed'], checked


def test_default_rank_carries_previous_points_by_rank_slot_not_team_or_cavg_slot():
    items, codes, slots = permuted_rank_fixture()
    fixtures = [{'id': item['match_id'], 'data': deepcopy(item['match'])} for item in items if item['side'] == 'H']
    for f in fixtures:
        f['data']['round'] = 2
    block = slots['seasonSlotMappings']['2024-2025']
    result = {'documents': delivery.round_default_documents(fixtures, codes,
        block['cavgSlotToCodeTeamCodeMapping'], {}, rank_slots=block['rankSlotToCodeTeamCodeMapping'],
        previous_rank={'WTT20': 30, 'WRK20': 4, 'WGR20': 2})}
    rank = docs(result, 'rank')[0]
    assert (rank['WTT20'], rank['WRK20'], rank['WGR20']) == (31, 4, 2)
    assert rank['WTT1'] == 2 and 'WTT101' not in rank


def test_partial_rank_rolls_later_rounds_forward_using_permuted_slots():
    items, codes, slots = permuted_rank_fixture()
    first = [{'id': item['match_id'], 'data': deepcopy(item['match'])} for item in items if item['side'] == 'H']
    second = deepcopy(first)
    for row in second:
        row['id'] += '-r2'; row['data']['round'] = 2
    partial = build_aggregates(items[:2], codes, slots, round_only=True,
                               fixture_numbers=delivery.round_fixture_numbers(first + second))
    delivery.complete_scheduled_aggregates(partial, first + second, codes, slots, {}, items[:2])
    ranks = {row['Round']: row for row in docs(partial, 'rank')}
    assert ranks[1]['WTT20'] == 3 and ranks[1]['WTT19'] == 0
    assert ranks[2]['WTT20'] == 4 and ranks[2]['WTT19'] == 1
    assert ranks[1]['RAV20'] == 51 and ranks[1]['RAV1'] == 40
    assert all('WTT101' not in row for row in ranks.values())


def test_old_team_code_rank_history_is_read_without_touching_source_or_new_slots():
    _, _, slots = permuted_rank_fixture()
    old = {'WTT101': 30, 'WDL101': 3, 'RAV101': 71, 'WTT120': 5}
    before = deepcopy(old)
    converted = delivery.normalize_rank_slots(old, slots, '2024-2025')
    assert converted['WTT20'] == 30 and converted['RAV20'] == 71 and converted['WTT1'] == 5
    assert 'WTT101' not in converted and old == before
    assert delivery.normalize_rank_slots(converted, slots, '2024-2025') == converted
    uploaded = {'WTT1': 30, 'WTT20': 5}
    assert delivery.normalize_rank_slots(uploaded, slots, '2024-2025')['WTT1'] == 30


def test_rank_slot_mapping_rejects_missing_duplicate_and_wrong_slot_metadata():
    items, codes, slots = permuted_rank_fixture()
    block = slots['seasonSlotMappings']['2024-2025']
    for mutate in [lambda m: m.pop('20'),
                   lambda m: m['20'].update(codeTeamCode=m['1']['codeTeamCode']),
                   lambda m: m['20'].update(rankSlot=19)]:
        broken = deepcopy(slots)
        mutate(broken['seasonSlotMappings']['2024-2025']['rankSlotToCodeTeamCodeMapping'])
        with pytest.raises(BackendError):
            delivery.rank_slot_numbers(broken, '2024-2025')
    block.pop('rankSlotToCodeTeamCodeMapping')
    generated = build_aggregates(items, codes, slots)
    assert generated['errors'] and not generated['complete']


def test_rank_delivery_rejects_team_code_numbered_payloads():
    with pytest.raises(BackendError, match='rank payload fields'):
        validate_document({'collection': 'rank', 'document_id': 'rank',
                           'data': {'PlSeason': '2024-2025', 'Round': 1, 'WDL101': 3}})



def test_default_capture_reads_old_history_through_rank_slots(tmp_path):
    items, codes, slots = permuted_rank_fixture()
    fixtures = [{'id': i['match_id'], 'data': deepcopy(i['match'])} for i in items if i['side'] == 'H']
    for fixture in fixtures:
        fixture['data']['round'] = 13
    previous = {'id': 'round10', 'data': {'Round': 10, 'PlSeason': '2024-2025',
                **{f'WTT{n + 100}': 20 for n in range(1, 21)}, 'WRK101': 8}}
    prior_rows = [{'id': 'win', 'data': {'gm_round': 11, 't_code': 'T01', 'GOAL': 3, 'Goal': 0}},
                  {'id': 'loss', 'data': {'gm_round': 12, 't_code': 'T01', 'GOAL': 0, 'Goal': 1}}]
    source = object.__new__(delivery.SourceCapture)
    source.did, source.target = object(), object()
    source.documents, source.queries = {}, []
    def rows(client, path, filters=(), **kwargs):
        if client is source.did:
            return fixtures
        if path == 'code':
            return [{'id': str(n), **row} for n, row in enumerate(codes)]
        if path == 'rank' and ('Round', '<', 13) in filters:
            return [previous]
        if path == 'pMST' and len(filters) == 1:
            return prior_rows
        return []
    source.rows = rows
    slot_path = tmp_path / 'slots.json'
    slot_path.write_text(json.dumps(slots), encoding='utf-8')
    report, _ = source.capture_defaults({'seasonId': '20242025', 'roundFrom': 13}, slot_path)
    assert report['validation_passed'], report['errors']
    rank = docs(report, 'rank')[0]
    assert rank['WTT20'] == 24 and rank['WTT19'] == 23
    assert rank['WRK20'] == 8 and rank['WGR20'] == 3
    assert previous['data']['WTT101'] == 20 and 'WTT20' not in previous['data']


def test_current_rank_mapping_missing_participant_is_reported_instead_of_using_team_code():
    items, codes, slots = permuted_rank_fixture()
    slots['seasonSlotMappings']['2024-2025']['rankSlotToCodeTeamCodeMapping']['20']['codeTeamCode'] = 999
    generated = build_aggregates(items, codes, slots)
    assert any('no slot for team code 101' in error for error in generated['errors'])
    assert not generated['complete']


def test_rank_excel_summaries_are_delivered_in_current_mode():
    items, codes, slots = aggregate_fixture()
    second = deepcopy(items)
    for item in second:
        item['match_id'] += '-r2'
        item['match']['round'] = 2
        item['recording']['teamRating']['jmx'] += 10
    aggregate = build_aggregates(items + second, codes, slots)
    ranks = docs(aggregate, 'rank')
    assert ranks[0]['Season'] == 60.5 and ranks[0]['S_Avg'] == 60.5
    assert ranks[0]['R_Rate'] == 0
    assert ranks[1]['Season'] == 35.3 and ranks[1]['S_Avg'] == 17.6
    assert ranks[1]['R_Gap'] == 10 and ranks[1]['R_Rate'] == .142
    for doc in aggregate['documents']:
        if doc['collection'] == 'rank':
            validate_document(doc)
    merged = delivery.delivery_payload('rank', ranks[1], {'Season': 999, 'S_Avg': 999, 'R_Rate': 999, 'note': 'keep'})
    assert merged['Season'] == 35.3 and merged['R_Rate'] == .142 and merged['note'] == 'keep'


def test_rank_excel_summary_defaults_and_missing_history():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': deepcopy(i['match'])} for i in items if i['side'] == 'H']
    for fixture in fixtures:
        fixture['data']['round'] = 13
    block = slots['seasonSlotMappings']['2024-2025']
    documents = delivery.round_default_documents(fixtures, codes,
        block['cavgSlotToCodeTeamCodeMapping'], {}, rank_slots=block['rankSlotToCodeTeamCodeMapping'])
    rank_doc = next(d for d in documents if d['collection'] == 'rank')
    assert rank_doc['data']['Season'] == 3.1
    assert rank_doc['data']['S_Avg'] == .2
    assert rank_doc['data']['R_Rate'] == 0
    validate_document(rank_doc)
    previous = delivery.round_default_documents(fixtures, codes,
        block['cavgSlotToCodeTeamCodeMapping'], {}, rank_slots=block['rankSlotToCodeTeamCodeMapping'],
        previous_rank={'R_Avg': 80})
    pending = next(d['data'] for d in previous if d['collection'] == 'rank')
    assert pending['R_Gap'] == -40 and pending['R_Rate'] == -1
    assert delivery.rank_excel_summary(2, 0, 40)['R_Rate'] == 0
    third = deepcopy(items)
    for item in third:
        item['match_id'] += '-r3'
        item['match']['round'] = 3
    rank = docs(build_aggregates(items + third, codes, slots), 'rank')[1]
    assert 'R_Gap' not in rank and 'R_Rate' not in rank
    assert rank['Season'] == 20.2 and rank['S_Avg'] == 6.7


# Common Code registry and season projection regressions.
def _common_code_test_team(number=1, name='Arsenal'):
    return {'Code': f'E-{number}', 'TCODE': f'E-{number}', 'Team Code': number,
            'No': number * 100, 'POSITION': number, 'IDX_NAME': f'IDX{number}',
            '구단(약자)': f'T{number}', 'FC Name(한글)': name, 'Full Name': name,
            '구단코드': 100 + number, '로고': f'https://example.com/{number}.svg'}


def test_common_info_uses_2026_baseline_and_fills_every_query_season_without_relegation_deletes():
    source = [
        {'id': 'old', 'data': dict(_common_code_test_team(), PlSeason='2021-2022', **{'Full Name': ''})},
        {'id': 'base', 'data': dict(_common_code_test_team(), PlSeason='2026-2027')},
        {'id': 'retired', 'data': dict(_common_code_test_team(2, 'Retired'), PlSeason='2026-2027')},
    ]
    before = deepcopy(source)
    plan = delivery.plan_new_season('2027-2028', [], source, {}, {}, require_complete_code=True)
    generated = {(r['data']['PlSeason'], r['data']['TCODE']): r for r in plan['documents']}
    assert generated['2021-2022', 'E-1']['document_id'] == 'old'
    assert generated['2021-2022', 'E-1']['data']['Full Name'] == 'Arsenal'
    assert generated['2027-2028', 'E-2']['data']['Full Name'] == 'Retired'
    assert generated['2021-2022', 'E-2']['data']['로고'].endswith('2.svg')
    assert source == before


def test_latest_common_edit_wins_across_seasons_without_changing_fixed_number():
    rows = [{'data': dict(_common_code_test_team(), PlSeason='2026-2027')},
            {'data': dict(_common_code_test_team(name='Updated'), PlSeason='2021-2022', codeSharedUpdatedAt='2027-01-01T00:00:00Z')}]
    common = delivery.common_code_registry(rows, require_complete=True)['E-1']
    assert common['Full Name'] == 'Updated' and common['Team Code'] == 1 and common['No'] == 100


def test_missing_display_fields_are_explicit_errors_and_never_successful_blank_candidates():
    broken = _common_code_test_team()
    broken.pop('구단코드')
    with pytest.raises(BackendError, match='Common code fields missing'):
        delivery.plan_new_season('2026-2027', [], [{'id': 'one', 'data': broken}], {}, {}, require_complete_code=True)


def test_source_conflicts_and_global_team_number_collisions_are_rejected():
    with pytest.raises(ValueError, match='conflict'):
        delivery.common_code_registry([{'data': dict(_common_code_test_team(), PlSeason='2026-2027')},
                              {'data': dict(_common_code_test_team(name='Different'), PlSeason='2026-2027')}])
    other = _common_code_test_team(2)
    other['Team Code'] = 1
    with pytest.raises(ValueError, match='unique'):
        delivery.common_code_registry([{'data': _common_code_test_team()}, {'data': other}])


def test_old_code_slot_does_not_override_season_json_and_is_removed_from_payload():
    items, codes, slots = aggregate_fixture()
    rows = [{'id': str(i), 'data': dict(row['data'], DID_CAVG_SLOT=99)} for i, row in enumerate(codes)]
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    plan = delivery.plan_new_season('2024-2025', fixtures, rows, {}, slots, require_complete_code=True, require_slots=True)
    assert plan['documents'] and all('DID_CAVG_SLOT' not in doc['data'] for doc in plan['documents'])
    assert plan['slots'] == slots
    for doc in plan['documents']:
        delivery.validate_document(doc)


def test_global_registry_can_contain_relegated_clubs_outside_the_twenty_mapped_teams():
    items, codes, slots = aggregate_fixture()
    extra = dict(_common_code_test_team(77), PlSeason='2024-2025')
    codes.append({'id': 'retired', 'data': extra})
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    plan = delivery.plan_new_season('2024-2025', fixtures, codes, {}, slots, require_slots=True)
    generated = delivery.build_aggregates(items, codes, slots)
    assert generated['complete']
    assert len(docs(generated, 'pMST')) == 20
    assert 'WDL77' not in docs(generated, 'rank')[0]
    assert any(d['data']['TCODE'] == 'E-77' for d in plan['documents'])


def test_complete_round_field_audit_blocks_missing_cavg_and_rank_fields():
    items, codes, slots = aggregate_fixture()
    fixtures = [{'id': i['match_id'], 'data': i['match']} for i in items if i['side'] == 'H']
    aggregate = delivery.build_aggregates(items, codes, slots)
    delivery.complete_scheduled_aggregates(aggregate, fixtures, codes, slots, {}, items)
    delivery.validate_aggregate_completeness(aggregate, fixtures)
    for collection, field in [('cAVG', 'C20-C'), ('rank', 'WGR20'), ('rAVG', 'MA10-WDL')]:
        broken = deepcopy(aggregate)
        docs(broken, collection)[0].pop(field)
        with pytest.raises(BackendError, match='required aggregate fields missing'):
            delivery.validate_aggregate_completeness(broken, fixtures)


def test_common_code_repairs_are_not_filtered_to_selected_season_only():
    source = [{'id': 'base', 'data': dict(_common_code_test_team(), PlSeason='2026-2027')}]
    plan = delivery.plan_new_season('2027-2028', [], source, {}, {}, require_complete_code=True)
    selected = [{'id': 'fixture', 'data': {'seasonId': '20272028', 'round': 1,
                                         'homeTeamId': 'E-1', 'awayTeamId': 'E-2'}}]
    retained = delivery.select_aggregate_documents(plan['documents'], selected)
    assert {d['data']['PlSeason'] for d in retained} == {'2026-2027', '2027-2028'}
