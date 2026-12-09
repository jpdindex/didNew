from datetime import date

import pytest
from backend.api.api_calendar_import import CalendarImportRequest, import_public_calendar, parse_events, validate_public_url
from backend.system.system_firestore import BackendError, CurrentUser


def feed(*events):
    return ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\n' + '\r\n'.join(events) + '\r\nEND:VCALENDAR\r\n').encode()


def event(uid, start, extra=''):
    return f'BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTART{start}\r\nSUMMARY:Arsenal v Chelsea\r\n{extra}\r\nEND:VEVENT'


@pytest.mark.parametrize('url', [
    'http://calendar.google.com/calendar/ical/test/public/basic.ics',
    'https://calendar.google.com.evil.test/calendar/ical/test/public/basic.ics',
    'https://calendar.google.com/calendar/ical/test/private-token/basic.ics',
    'https://127.0.0.1/calendar/ical/test/public/basic.ics',
    'https://calendar.google.com/calendar/ical/test%2fsecret/public/basic.ics',
])
def test_only_public_google_urls(url):
    with pytest.raises(BackendError):
        validate_public_url(url)


def test_london_time_rollover_and_all_day():
    events, skipped = parse_events(feed(
        event('summer', ':20260821T233000Z'),
        event('winter', ':20261202T200000Z'),
        event('day', ';VALUE=DATE:20260822'),
    ), date(2026, 8, 22), date(2026, 12, 2))
    by_id = {e['id'].split('|')[0]: e for e in events}
    assert by_id['summer']['start']['dateTime'] == '2026-08-22T00:30:00+01:00'
    assert by_id['winter']['start']['dateTime'] == '2026-12-02T20:00:00+00:00'
    assert by_id['day']['start'] == {'date': '2026-08-22'}
    assert skipped == 0


def test_cancelled_latest_revision_and_unsupported_events():
    events, skipped = parse_events(feed(
        event('same', ':20261202T200000Z', 'SEQUENCE:0'),
        event('same', ':20261202T200000Z', 'SEQUENCE:1\r\nSTATUS:CANCELLED'),
        event('floating', ':20261202T200000'),
        event('repeat', ':20261202T200000Z', 'RRULE:FREQ=WEEKLY'),
    ), date(2026, 12, 1), date(2026, 12, 31))
    assert events == []
    assert skipped == 2


def test_empty_feed():
    assert parse_events(feed(), date(2026, 1, 1), date(2026, 12, 31)) == ([], 0)


def test_laliga_uses_madrid_date_boundaries():
    content = feed(event('late', ':20261205T233000Z'))
    assert parse_events(content, date(2026, 12, 5), date(2026, 12, 5), 'Europe/Madrid') == ([], 0)
    events, _ = parse_events(content, date(2026, 12, 6), date(2026, 12, 6), 'Europe/Madrid')
    assert events[0]['start']['dateTime'] == '2026-12-06T00:30:00+01:00'


def test_laliga_timezone_includes_summer_offset():
    events, _ = parse_events(feed(event('summer', ':20260821T190000Z')), date(2026, 8, 21), date(2026, 8, 21), 'Europe/Madrid')
    assert events[0]['start']['dateTime'] == '2026-08-21T21:00:00+02:00'


def test_endpoint_parses_public_feed_without_database_writes(monkeypatch):
    import backend.api.api_calendar_import as module
    class Response:
        status_code = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def iter_bytes(self):
            yield feed(event('fixture', ':20261202T200000Z'))
    monkeypatch.setattr(module.httpx, 'stream', lambda *args, **kwargs: Response())
    payload = {'url': 'https://calendar.google.com/calendar/ical/example%40group.calendar.google.com/public/basic.ics', 'start': '2026-12-01', 'end': '2026-12-31'}
    user = CurrentUser(uid='test', claims={})
    result = import_public_calendar(CalendarImportRequest(**payload), user)
    assert result['events'][0]['summary'] == 'Arsenal v Chelsea'
    payload['end'] = '2026-01-01'
    with pytest.raises(BackendError) as error:
        import_public_calendar(CalendarImportRequest(**payload), user)
    assert error.value.status_code == 400


def time_update(**overrides):
    from backend.api.api_calendar_import import ScheduleTimeUpdate
    values = dict(gmId='20262027epl0001', leagueId='EPL', seasonId='20262027',
                  homeTeamId='HOME', awayTeamId='AWAY', previousDate='2026.12.05',
                  previousKickoffTime='15:00', date='2026-12-18', kickoffTime='20:00')
    values.update(overrides)
    return ScheduleTimeUpdate(**values)


def test_schedule_patch_only_changes_time_and_preserves_records():
    from backend.api.api_calendar_import import schedule_time_patch
    current = dict(leagueId='EPL', seasonId='20262027', homeTeamId='HOME', awayTeamId='AWAY',
                   date='2026-12-05', kickoffTime='15:00', round=14,
                   score={'home': 3, 'away': 2}, recording={'id': 'keep'})
    patch = schedule_time_patch(current, time_update())
    assert set(patch) == {'date', 'kickoffTime', 'updatedAt'}
    assert patch['date'] == '2026.12.18'
    assert patch['kickoffTime'] == '20:00'
    assert current['date'] == '2026-12-05'
    assert current['score'] == {'home': 3, 'away': 2}


@pytest.mark.parametrize('changed', [
    {'date': '2026-12-06'}, {'kickoffTime': '16:00'},
    {'homeTeamId': 'OTHER'}, {'seasonId': '20272028'},
])
def test_schedule_patch_rejects_stale_preview(changed):
    from backend.api.api_calendar_import import schedule_time_patch
    current = dict(leagueId='EPL', seasonId='20262027', homeTeamId='HOME', awayTeamId='AWAY',
                   date='2026-12-05', kickoffTime='15:00')
    current.update(changed)
    with pytest.raises(BackendError) as error:
        schedule_time_patch(current, time_update())
    assert error.value.status_code == 409


@pytest.mark.parametrize('summary_exists', [True, False])
def test_schedule_commit_updates_match_and_existing_summary_atomically(monkeypatch, summary_exists):
    from unittest.mock import Mock
    import backend.api.api_calendar_import as module
    db = Mock()
    match_ref = db.collection.return_value.document.return_value
    summary_ref = match_ref.collection.return_value.document.return_value
    current = dict(leagueId='EPL', seasonId='20262027', homeTeamId='HOME', awayTeamId='AWAY',
                   date='2026-12-05', kickoffTime='15:00', score={'home': 3, 'away': 2})
    match_ref.get.return_value.exists = True
    match_ref.get.return_value.to_dict.return_value = current
    summary_ref.get.return_value.exists = summary_exists
    monkeypatch.setattr(module, 'get_firestore_client', lambda: db)
    monkeypatch.setattr(module.firestore, 'transactional', lambda fn: fn)
    result = module.update_schedule_time(time_update())
    transaction = db.transaction.return_value
    assert result['date'] == '2026.12.18'
    assert transaction.update.call_count == (2 if summary_exists else 1)
    assert transaction.update.call_args_list[0].args[0] is match_ref
    for call in transaction.update.call_args_list:
        assert set(call.args[1]) == {'date', 'kickoffTime', 'updatedAt'}
    if summary_exists:
        assert transaction.update.call_args_list[1].args[0] is summary_ref
    match_ref.get.assert_called_once_with(transaction=transaction)
    summary_ref.get.assert_called_once_with(transaction=transaction)
