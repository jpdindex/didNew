export interface CalendarEvent {
  id: string
  summary?: string
  description?: string
  location?: string
  status?: string
  roundOverride?: string
  start?: { dateTime?: string; date?: string }
}

export interface CalendarComparison {
  status: 'new' | 'registered' | 'changed' | 'review'
  gmId?: string
  previousDate?: string
  previousKickoffTime?: string
  message?: string
}

export function calendarTimeZone(leagueId: string): string {
  return leagueId === 'LALIGA' ? 'Europe/Madrid' : 'Europe/London'
}

export function compareCalendarFixture(event: CalendarEvent, homeTeamId: string, awayTeamId: string, matches: {
  id: string; homeTeamId: string; awayTeamId: string; date: string;
  kickoffTime?: string; round?: number; matchType: string;
}[], timeZone = 'Europe/London'): CalendarComparison {
  if (!homeTeamId || !awayTeamId) return { status: 'review', message: '팀 확인 필요' }
  const candidates = matches.filter(match => match.homeTeamId === homeTeamId && match.awayTeamId === awayTeamId)
  if (!candidates.length) return { status: 'new' }
  const match = candidates[0]!
  const fixture = calendarFixture(event, timeZone)
  if (candidates.length !== 1 || match.matchType !== 'league'
    || (fixture.round && match.round && Number(fixture.round) !== match.round)) {
    return { status: 'review', message: '기존 경기 매칭 확인 필요' }
  }
  const details = { gmId: match.id, previousDate: match.date, previousKickoffTime: match.kickoffTime || '' }
  if (!fixture.date || !fixture.kickoffTime) return { ...details, status: 'review', message: '캘린더 시간 미정' }
  return { ...details, status: match.date.replaceAll('-', '.') !== fixture.date
    || (match.kickoffTime || '') !== fixture.kickoffTime ? 'changed' : 'registered' }
}

// Both 20-team leagues reserve ten match IDs per round, regardless of kickoff date.
export function leagueRoundSerial(round: number, occupied: ReadonlySet<number>): number {
  if (!Number.isInteger(round) || round < 1 || round > 38) throw new Error('라운드는 1~38로 입력하세요.')
  const start = (round - 1) * 10 + 1
  for (let serial = start; serial < start + 10; serial++) {
    if (!occupied.has(serial)) return serial
  }
  throw new Error(`${round}라운드 번호 ${String(start).padStart(4, '0')}~${String(start + 9).padStart(4, '0')}가 모두 사용 중입니다.`)
}

export function calendarFixture(event: CalendarEvent, timeZone = 'Europe/London') {
  const title = (event.summary || '').replace(/^[^\p{L}\p{N}]+/u, '')
  const matchup = title.split(/\s+(?:대|vs?\.?|versus|–|—|-)\s+/i)
  const start = event.start?.dateTime
  let date = event.start?.date?.replaceAll('-', '.') || ''
  let kickoffTime = ''
  if (start && /(?:Z|[+-]\d{2}:\d{2})$/i.test(start) && Number.isFinite(Date.parse(start))) {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).formatToParts(new Date(start))
    const value = (key: string) => parts.find(part => part.type === key)?.value || ''
    date = `${value('year')}.${value('month')}.${value('day')}`
    kickoffTime = `${value('hour')}:${value('minute')}`
  }
  const round = event.roundOverride ?? /(?:match\s*week|game\s*week|round|jornada|\bMW|매치(?:\s*위크)?|라운드)\s*(\d{1,2})\b/i.exec(`${title} ${event.description || ''}`)?.[1] ?? ''
  return { date, kickoffTime, round, homeName: matchup.length === 2 ? matchup[0]!.trim() : '', awayName: matchup.length === 2 ? matchup[1]!.trim() : '' }
}

export function normalizeCalendarTeam(value: string) {
  const normalized = value.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
    .replace(/\b(?:fc|afc|cf|football club)\b/g, '').replace(/[^\p{L}\p{N}]/gu, '')
  // Calendar publisher names differ from the existing teams' English names.
  const aliases: Record<string, string> = {
    atleticodemadrid: 'atleticomadrid',
    celta: 'celtavigo', rcceltadevigo: 'celtavigo',
    rcdeportivo: 'deportivoacoruna',
    rcdespanyoldebarcelona: 'espanyol', rcdespanyol: 'espanyol',
    rracingclub: 'racingsantander',
  }
  return aliases[normalized] || normalized
}
