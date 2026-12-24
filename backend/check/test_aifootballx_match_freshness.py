from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from backend.system import system_aifootballx as delivery
from backend.system.system_firestore import BackendError


@pytest.fixture
def match_capture(monkeypatch):
    state = SimpleNamespace(data={'jpd-did': {}, 'aifootballx': {}}, projections=[], reads=[])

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
            state.reads.append(('query', self.client.project, self.path))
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
        def get_all(self, refs, **kwargs):
            refs = list(refs)
            state.reads.append(('documents', self.project, tuple(ref.path for ref in refs)))
            return [snapshot(self, ref.path) for ref in refs]

    state.generate_delivery = delivery.generate_delivery
    monkeypatch.setattr(delivery, 'generate_delivery', lambda evidence, selected, *args, **kwargs:
        delivery.finish_delivery([], [], [], {}, 'matches', len(selected)))

    def capture(read_cache=None, **scope):
        source = delivery.SourceCapture(Client('jpd-did'), Client('aifootballx'))
        source.preview_read_cache = read_cache
        source.query = lambda client, path, filters: Query(client, path, filters)
        request = {'seasonId': '20262027', 'mode': 'matches', 'sourceMode': 'auto',
                   'roundFrom': 3, 'roundTo': 3, **scope}
        report, guards = source.capture(request, None)
        state.report = report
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


def test_preview_reuses_common_reads_with_identical_payloads_and_guards(match_capture):
    state = match_capture
    _, first_expected = state.capture()
    report = deepcopy(state.report)
    _, second_expected = state.capture(roundFrom=4, roundTo=4)
    state.reads.clear()
    cache = delivery.PreviewReadCache()
    _, first = state.capture(read_cache=cache)
    assert state.report == report
    source, second = state.capture(read_cache=cache, roundFrom=4, roundTo=4)
    assert first == first_expected and second == second_expected
    assert state.reads.count(('query', 'jpd-did', 'matches')) == 1
    assert state.reads.count(('query', 'jpd-did', 'leagues')) == 1
    assert state.reads.count(('query', 'aifootballx', 'code')) == 1
    assert cache.hits >= 4
    source.assert_fresh(delivery.merge_guards(first, second))


@pytest.mark.parametrize('change', ['edit', 'delete', 'create'])
def test_cached_document_versions_and_missing_documents_remain_guarded(match_capture, change):
    state = match_capture
    cache = delivery.PreviewReadCache()
    source, _ = state.capture(read_cache=cache)
    path = 'players/cache-test'
    if change != 'create':
        state.put(path, {'height': 180})
    expected = source.get(path)
    if change == 'delete':
        del state.data['jpd-did'][path]
    else:
        state.put(path, {'height': 181}, 'v2')
    source2, _ = state.capture(read_cache=cache)
    assert source2.get(path) == expected
    with pytest.raises(BackendError, match='DID source changed'):
        source2.assert_fresh({'documents': source2.documents, 'queries': []})
    assert source2.preview_read_cache is cache
    fresh, _ = state.capture(read_cache=delivery.PreviewReadCache())
    assert fresh.get(path) == (None if change == 'delete' else {'height': 181})


@pytest.mark.parametrize('project,path', [
    ('jpd-did', 'players/p/contracts'), ('aifootballx', 'dMST'),
])
@pytest.mark.parametrize('change', ['edit', 'delete', 'add'])
def test_reused_query_membership_and_versions_cannot_hide_changes(match_capture, project, path, change):
    state = match_capture
    state.put(path + '/one', {'from': '2026-01-01'}, project=project)
    cache = delivery.PreviewReadCache()
    source, _ = state.capture(read_cache=cache)
    client = source.did if project == 'jpd-did' else source.target
    options = {'source': True} if project == 'jpd-did' else {'guard_target': True}
    first = source.rows(client, path, **options)
    if change == 'delete':
        del state.data[project][path + '/one']
    elif change == 'add':
        state.put(path + '/two', {'from': '2026-02-01'}, 'v2', project)
    else:
        state.put(path + '/one', {'from': '2026-02-01'}, 'v2', project)
    assert source.rows(client, path, **options) == first
    with pytest.raises(BackendError, match='source (?:collection )?changed'):
        source.assert_fresh({'documents': {}, 'queries': [source.queries[-1]]})


def test_live_code_reference_check_bypasses_preview_cache(match_capture, monkeypatch):
    state = match_capture
    state.put('code/one', {'value': 'before'}, project='aifootballx')
    cache = delivery.PreviewReadCache()
    source, _ = state.capture(read_cache=cache)
    monkeypatch.setattr(delivery, 'code_reference', lambda rows, scope=None:
                        {r['id']: r['data']['value'] for r in rows})
    state.put('code/one', {'value': 'after'}, 'v2', 'aifootballx')
    with pytest.raises(BackendError, match='Destination team code configuration changed'):
        source.assert_fresh({'documents': {}, 'queries': [], 'reference_code': {'one': 'before'}})
    assert source.preview_read_cache is cache


def test_cached_schedule_keeps_selected_full_versions_and_aggregate_guards(match_capture):
    state = match_capture
    cache = delivery.PreviewReadCache()
    _, first = state.capture(read_cache=cache)
    source, second = state.capture(read_cache=cache, roundFrom=4, roundTo=4)
    source.rows(source.did, 'matches', [('seasonId', '==', '20262027'), ('leagueId', '==', 'EPL')],
                source=True, bound=2000)
    aggregate = {'documents': {}, 'queries': [source.queries[-1]], 'delivery_groups': []}
    combined = delivery.merge_guards(first, second)
    assert combined['documents']['matches/m04'] == 'v1'
    state.data['jpd-did']['matches/m16']['version'] = 'v2'
    source.assert_fresh(combined)
    unified = {'documents': combined['documents'], 'queries': combined['queries'], 'delivery_groups': []}
    with pytest.raises(BackendError, match='source collection changed'):
        source.assert_fresh(delivery.merge_guards(unified, aggregate))
    state.data['jpd-did']['matches/m04']['version'] = 'v2'
    with pytest.raises(BackendError, match='DID source changed'):
        source.assert_fresh(combined)


@pytest.mark.parametrize('project,path', [
    ('jpd-did', 'matches/m03/recordings/H/records'), ('aifootballx', 'TACTIC'),
])
def test_raw_and_tactic_queries_are_not_retained_in_cache(match_capture, project, path):
    state = match_capture
    source, _ = state.capture(read_cache=delivery.PreviewReadCache())
    client = source.did if project == 'jpd-did' else source.target
    state.put(path + '/one', {'t_code': 'wrong'}, project=project)
    assert source.rows(client, path)[0]['data']['t_code'] == 'wrong'
    state.put(path + '/one', {'t_code': 'correct'}, 'v2', project)
    assert source.rows(client, path)[0]['data']['t_code'] == 'correct'


def test_preview_cache_values_are_private_and_retained_memory_is_bounded():
    cache = delivery.PreviewReadCache(max_bytes=64, max_entry_bytes=48, max_entries=2)
    cache.put('first', ['x' * 24])
    copy = cache.get('first')
    copy.append('edited')
    assert cache.get('first') == ['x' * 24]
    cache.put('second', ['y' * 24])
    cache.get('first')
    cache.put('third', ['z' * 24])
    assert cache.get('second') is None
    assert cache.bytes <= 64 and len(cache.entries) <= 2
    cache.put('first', 'oversized' * 100)
    assert cache.get('first') is None
    cache.clear()
    assert cache.bytes == 0 and not cache.entries


def test_profile_batch_read_reuses_snapshots_without_extra_document_round_trips(match_capture):
    state = match_capture
    source, _ = state.capture(read_cache=delivery.PreviewReadCache())
    paths = [f'players/profile-{n}' for n in range(205)]
    for path in paths:
        state.put(path, {'height': 180})
    state.reads.clear()
    first = source.get_many(paths)
    batches = [entry[2] for entry in state.reads if entry[0] == 'documents']
    assert len(first) == 205 and list(map(len, batches)) == [100, 100, 5]
    state.reads.clear()
    assert source.get_many(paths) == first
    assert not state.reads
    assert all(source.documents[path] == 'v1' for path in paths)


def test_cached_capture_still_finds_wrong_team_tactic_and_observes_admin_correction(match_capture, monkeypatch):
    from backend.check.check_aifootballx import preview_fixture

    state = match_capture
    monkeypatch.setattr(delivery, 'generate_delivery', state.generate_delivery)
    evidence, _ = preview_fixture()
    evidence['did_matches'][0] = {'id': 'm03', 'data': {
        **evidence['did_matches'][0]['data'], 'seasonId': '20262027', 'round': 3}}
    state.put('matches/m03', evidence['did_matches'][0]['data'])
    for item in evidence['source_recordings']:
        item.update(match_id='m03', match=deepcopy(evidence['did_matches'][0]['data']))
        item['recording']['teamRating'].update(apxGrade='F', tpxGrade='F', fpxGrade='F')
        base = f'matches/m03/recordings/{item["side"]}'
        state.put(base, item['recording'])
        for row in item['children']['records']:
            state.put(base + '/records/' + row['id'], row['data'])
    for n, row in enumerate(evidence['ai_samples']['code']):
        state.put(f'code/{n}', row['data'], project='aifootballx')
    preview = delivery.build_preview(evidence, 'm03', covers=lambda *args: True)
    target = next(doc for doc in preview['documents'] if doc['collection'] == 'TACTIC')
    path = 'TACTIC/legacy-wrong-team'
    legacy = {k: v for k, v in target['data'].items() if k != delivery.TACTIC_SOURCE_FIELD}
    state.put(path, {**legacy, 't_code': 'WRONG'}, project='aifootballx')
    cache = delivery.PreviewReadCache()
    for _ in range(2):
        state.capture(read_cache=cache)
        assert not state.report['validation_passed']
        assert any('TACTIC: 1 unmatched target documents' in e for e in state.report['errors'])
    state.put(path, legacy, 'v2', 'aifootballx')
    state.capture(read_cache=cache)
    assert state.report['validation_passed'], state.report['errors']
    assert cache.hits > 0
