from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from backend.system import system_aifootballx as delivery
from backend.system.system_firestore import BackendError


@pytest.fixture
def match_capture(monkeypatch):
    state = SimpleNamespace(data={'jpd-did': {}, 'aifootballx': {}}, projections=[])

    def put(path, data, version='v1', project='jpd-did'):
        state.data[project][path] = {'data': deepcopy(data), 'version': version}

    for number in (3, 4, 16):
        mid = f'm{number:02d}'
        put(f'matches/{mid}', {'seasonId': '20262027', 'leagueId': 'EPL', 'round': number,
                              'homeTeamId': f'H{number}', 'awayTeamId': f'A{number}',
                              'date': '2026.09.01', 'status': 'scheduled', 'updatedAt': 'old'})
        for side in ('H', 'A'):
            put(f'matches/{mid}/recordings/{side}', {'status': 'final', 'teamId': f'{side}{number}',
                'kpi': {'DAP': 1}, 'kpiVersion': 1, 'ratingBasedOn': 1, 'teamRating': {'jmx': 70}})

    def snapshot(client, path, fields=None):
        stored = state.data[client.project].get(path)
        data = deepcopy(stored['data']) if stored else None
        if data is not None and fields is not None:
            data = {field: data[field] for field in fields if field in data}
        version = stored['version'] if stored else None
        return SimpleNamespace(id=path.rsplit('/', 1)[-1], reference=SimpleNamespace(path=path),
                               exists=stored is not None, to_dict=lambda: deepcopy(data),
                               update_time=SimpleNamespace(isoformat=lambda: version))

    class Query:
        def __init__(self, client, path, filters=(), fields=None, bound=None):
            self.client, self.path, self.filters = client, path, filters
            self.fields, self.bound = fields, bound

        def select(self, fields):
            state.projections.append((self.client.project, self.path, fields))
            return Query(self.client, self.path, self.filters, fields, self.bound)

        def limit(self, bound):
            return Query(self.client, self.path, self.filters, self.fields, bound)

        def stream(self, **kwargs):
            paths = []
            for path, stored in sorted(state.data[self.client.project].items()):
                if path.rpartition('/')[0] != self.path:
                    continue
                if all(stored['data'].get(field) == value for field, op, value in self.filters):
                    paths.append(path)
            return iter(snapshot(self.client, path, self.fields) for path in paths[:self.bound])

    class Client:
        def __init__(self, project): self.project = project
        def document(self, path):
            return SimpleNamespace(path=path, get=lambda **kwargs: snapshot(self, path))
        def collection(self, path): return Query(self, path)
        def get_all(self, refs, **kwargs): return [snapshot(self, ref.path) for ref in refs]

    monkeypatch.setattr(delivery, 'generate_delivery', lambda evidence, selected, *args, **kwargs:
        delivery.finish_delivery([], [], [], {}, 'matches', len(selected)))

    def capture(**scope):
        source = delivery.SourceCapture(Client('jpd-did'), Client('aifootballx'))
        source.query = lambda client, path, filters: Query(client, path, filters)
        request = {'seasonId': '20262027', 'mode': 'matches', 'sourceMode': 'auto',
                   'roundFrom': 3, 'roundTo': 3, **scope}
        report, guards = source.capture(request, None)
        return source, json.loads(json.dumps(guards))

    state.put, state.capture = put, capture
    return state


def test_match_preview_ignores_outside_recording_and_header_edits_across_chunks(match_capture):
    state = match_capture
    source, first = state.capture()
    header = state.data['jpd-did']['matches/m16']
    header['data'].update(status='final', updatedAt='new', date='2026.12.20', score={'home': 2})
    header['version'] = 'v2'
    state.put('matches/m16/recordings/H', {'kpiVersion': 2, 'teamRating': {'jmx': 85}}, 'v2')
    state.put('matches/m16/recordings/H/records/new', {'playerId': 'changed'}, 'v2')
    source.assert_fresh(first)

    next_source, second = state.capture(roundFrom=4, roundTo=4)
    combined = delivery.merge_guards(first, second)
    next_source.assert_fresh(combined)
    assert 'matches/m03' in combined['documents'] and 'matches/m04' in combined['documents']
    assert 'matches/m16' not in combined['documents']
    assert ('jpd-did', 'matches', list(delivery.SourceCapture.MATCH_FIXTURE_FIELDS)) in state.projections


@pytest.mark.parametrize('scope', [{}, {'roundFrom': None, 'roundTo': None, 'matchId': 'm03'}])
def test_selected_match_header_updates_still_require_a_new_preview(match_capture, scope):
    source, guards = match_capture.capture(**scope)
    match_capture.data['jpd-did']['matches/m03']['version'] = 'v2'
    with pytest.raises(BackendError, match='DID source changed'):
        source.assert_fresh(guards)
    _, current = match_capture.capture(**scope)
    with pytest.raises(BackendError, match='DID source changed'):
        delivery.merge_guards(guards, current)


@pytest.mark.parametrize('change', [
    {'round': 15}, {'round': 3}, {'homeTeamId': 'another-home'}, {'awayTeamId': 'another-away'},
    {'seasonId': '20252026'}, {'leagueId': 'LALIGA'},
])
def test_outside_fixture_identity_changes_still_block_match_delivery(match_capture, change):
    source, guards = match_capture.capture()
    match_capture.data['jpd-did']['matches/m16']['data'].update(change)
    with pytest.raises(BackendError, match='source collection changed'):
        source.assert_fresh(guards)


@pytest.mark.parametrize('change', ['add', 'remove', 'replace_id'])
def test_schedule_membership_changes_still_block_number_allocation(match_capture, change):
    source, guards = match_capture.capture()
    rows = match_capture.data['jpd-did']
    if change == 'add':
        match_capture.put('matches/new', {**rows['matches/m16']['data'], 'homeTeamId': 'new-home'})
    elif change == 'remove':
        del rows['matches/m16']
    else:
        rows['matches/renamed'] = rows.pop('matches/m16')
    with pytest.raises(BackendError, match='source collection changed'):
        source.assert_fresh(guards)


@pytest.mark.parametrize('path,body', [
    ('matches/m03/recordings/H', {'status': 'final', 'kpiVersion': 2}),
    ('matches/m03/recordings/H/records/new', {'playerId': 'changed'}),
    ('matches/m03/recordings/H/playerStats/player', {'jmx': 81}),
])
def test_selected_match_record_kpi_and_rating_changes_still_block(match_capture, path, body):
    source, guards = match_capture.capture()
    match_capture.put(path, body, 'v2')
    with pytest.raises(BackendError, match='source (?:collection )?changed'):
        source.assert_fresh(guards)


def test_all_retains_aggregate_full_version_guard_for_shared_season_query(match_capture):
    source, details = match_capture.capture()
    rows = source.rows(source.did, 'matches', [('seasonId', '==', '20262027'), ('leagueId', '==', 'EPL')],
                       source=True, bound=2000)
    assert len(rows) == 3
    aggregate = {'documents': {}, 'queries': [source.queries[-1]], 'delivery_groups': []}
    unified_details = {'documents': details['documents'], 'queries': details['queries'],
                       'delivery_groups': [{k: v for k, v in details.items() if k not in ('documents', 'queries')}]}
    combined = delivery.merge_guards(unified_details, json.loads(json.dumps(aggregate)))
    assert len([g for g in combined['queries'] if g.get('path') == 'matches']) == 2
    source.assert_fresh(combined)
    match_capture.data['jpd-did']['matches/m16']['version'] = 'v2'
    source.assert_fresh(details)
    with pytest.raises(BackendError, match='source collection changed'):
        source.assert_fresh(combined)


def test_changed_schedule_fingerprints_cannot_merge_across_chunks(match_capture):
    _, first = match_capture.capture()
    match_capture.data['jpd-did']['matches/m16']['data']['homeTeamId'] = 'another-home'
    _, second = match_capture.capture(roundFrom=4, roundTo=4)
    with pytest.raises(BackendError, match='source collection changed'):
        delivery.merge_guards(first, second)
