"""Read public Google iCalendar feeds; no Google credentials or database writes."""
from datetime import date, datetime
import re
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo
from typing import Literal

import httpx
from fastapi import APIRouter, Depends
from firebase_admin import firestore
from icalendar import Calendar
from pydantic import BaseModel, Field

from backend.system.system_firestore import BackendError, RequiredUser, JpdDidData, get_firestore_client, utc_now
from backend.api.api_player_requests import manager_user

router = APIRouter(prefix='/calendar-import', tags=['calendar-import'])
LEAGUE_TIMEZONES = {'EPL': 'Europe/London', 'LALIGA': 'Europe/Madrid'}
MAX_BYTES = 4 * 1024 * 1024


class ScheduleTimeUpdate(BaseModel):
    model_config = {'extra': 'forbid'}
    gmId: str = Field(min_length=15, max_length=200, pattern=r'^[A-Za-z0-9]+$')
    leagueId: str
    seasonId: str
    homeTeamId: str
    awayTeamId: str
    previousDate: str
    previousKickoffTime: str | None = Field(default=None, pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    date: date
    kickoffTime: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')


def schedule_time_patch(current: dict, body: ScheduleTimeUpdate) -> dict:
    expected = {key: getattr(body, key) for key in ('leagueId', 'seasonId', 'homeTeamId', 'awayTeamId')}
    if (any(current.get(key) != value for key, value in expected.items())
            or str(current.get('date', '')).replace('.', '-') != body.previousDate.replace('.', '-')
            or (current.get('kickoffTime') or '') != (body.previousKickoffTime or '')):
        raise BackendError('다른 곳에서 경기 정보가 변경되었습니다. 새로고침 후 다시 비교하세요.', 409, 'schedule_changed')
    return {'date': body.date.isoformat().replace('-', '.'), 'kickoffTime': body.kickoffTime, 'updatedAt': utc_now()}


@router.patch('/schedule-time', dependencies=[Depends(manager_user)])
def update_schedule_time(body: ScheduleTimeUpdate):
    db = get_firestore_client()
    match_ref = db.collection('matches').document(body.gmId)
    summary_ref = match_ref.collection('inputSummaries').document('current')

    @firestore.transactional
    def commit(transaction):
        snapshot = match_ref.get(transaction=transaction)
        summary = summary_ref.get(transaction=transaction)
        if not snapshot.exists:
            raise BackendError('경기가 삭제되었습니다. 새로고침하세요.', 404, 'match_not_found')
        values = schedule_time_patch(snapshot.to_dict() or {}, body)
        transaction.update(match_ref, values)
        if summary.exists:
            transaction.update(summary_ref, values)
        return values

    values = commit(db.transaction())
    with JpdDidData._match_cache_lock:
        JpdDidData._match_cache.pop(body.gmId, None)
    return {'gmId': body.gmId, 'date': values['date'], 'kickoffTime': values['kickoffTime']}


class CalendarImportRequest(BaseModel):
    url: str = Field(max_length=2048)
    start: date
    end: date
    leagueId: Literal['EPL', 'LALIGA'] = 'EPL'


def validate_public_url(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'calendar.google.com'
            or parsed.query or parsed.fragment
            or not re.fullmatch(r'/calendar/ical/[A-Za-z0-9_.@%+\-]+/public/basic\.ics', parsed.path)
            or '/' in unquote(parsed.path.split('/')[3])):
        raise BackendError('Google Calendar의 iCal 형식 공개 주소를 입력하세요.', 400, 'invalid_calendar_url')
    return url


def parse_events(content: bytes, start: date, end: date, time_zone: str = 'Europe/London') -> tuple[list[dict], int]:
    local_zone = ZoneInfo(time_zone)
    try:
        calendar = Calendar.from_ical(content)
    except (ValueError, TypeError) as exc:
        raise BackendError('캘린더 파일 형식을 읽지 못했습니다.', 422, 'invalid_calendar') from exc
    latest = {}
    skipped = 0
    for index, component in enumerate(calendar.walk('VEVENT')):
        key = (str(component.get('UID', index)), str(component.get('RECURRENCE-ID', '')))
        previous = latest.get(key)
        revision = (int(component.get('SEQUENCE', 0)), str(component.get('LAST-MODIFIED', component.get('DTSTAMP', ''))))
        if previous is None or revision >= previous[0]:
            latest[key] = (revision, component)
    events = []
    for key, (_, component) in latest.items():
        if str(component.get('STATUS', '')).upper() == 'CANCELLED':
            continue
        if component.get('RRULE') or component.get('RDATE'):
            skipped += 1
            continue
        value = getattr(component.get('DTSTART'), 'dt', None)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                skipped += 1
                continue
            local = value.astimezone(local_zone)
            event_date = local.date()
            event_start = {'dateTime': local.isoformat()}
        elif isinstance(value, date):
            event_date = value
            event_start = {'date': value.isoformat()}
        else:
            skipped += 1
            continue
        if start <= event_date <= end:
            events.append({
                'id': '|'.join(key), 'summary': str(component.get('SUMMARY', '')),
                'description': str(component.get('DESCRIPTION', '')),
                'location': str(component.get('LOCATION', '')), 'start': event_start,
            })
    events.sort(key=lambda event: event['start'].get('dateTime', event['start'].get('date', '')))
    return events, skipped


@router.post('/public-ical')
def import_public_calendar(body: CalendarImportRequest, _user: RequiredUser):
    url = validate_public_url(body.url.strip())
    if body.start > body.end or (body.end - body.start).days > 400:
        raise BackendError('조회 기간은 시작일부터 최대 400일로 선택하세요.', 400, 'invalid_calendar_range')
    try:
        # Strict allowlist and no redirects prevent arbitrary server fetches.
        with httpx.stream('GET', url, timeout=20, follow_redirects=False) as response:
            if response.status_code != 200:
                raise BackendError('공개 캘린더를 읽지 못했습니다. 공개 설정과 주소를 확인하세요.', 422, 'calendar_not_public')
            chunks = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise BackendError('캘린더 파일이 너무 큽니다 (최대 4MB).', 422, 'calendar_too_large')
                chunks.append(chunk)
    except httpx.HTTPError as exc:
        raise BackendError('캘린더 서버에 연결하지 못했습니다. 잠시 후 다시 조회하세요.', 502, 'calendar_unavailable') from exc
    events, skipped = parse_events(b''.join(chunks), body.start, body.end, LEAGUE_TIMEZONES[body.leagueId])
    return {'events': events, 'skipped': skipped}
