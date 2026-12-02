export interface CalendarEvent {
  id: string
  summary?: string
  description?: string
  location?: string
  status?: string
  roundOverride?: string
  start?: { dateTime?: string; date?: string }
}

export function calendarFixture(event: CalendarEvent) {
  const title = (event.summary || '').replace(/^[^\p{L}\p{N}]+/u, '')
  const matchup = title.split(/\s+(?:대|vs?\.?|versus|–|—|-)\s+/i)
  const start = event.start?.dateTime
  let date = event.start?.date?.replaceAll('-', '.') || ''
  let kickoffTime = ''
  if (start && /(?:Z|[+-]\d{2}:\d{2})$/i.test(start) && Number.isFinite(Date.parse(start))) {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Europe/London', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).formatToParts(new Date(start))
    const value = (key: string) => parts.find(part => part.type === key)?.value || ''
    date = `${value('year')}.${value('month')}.${value('day')}`
    kickoffTime = `${value('hour')}:${value('minute')}`
  }
  const round = event.roundOverride ?? /(?:match\s*week|game\s*week|round|\bMW|매치(?:\s*위크)?|라운드)\s*(\d{1,2})\b/i.exec(`${title} ${event.description || ''}`)?.[1] ?? ''
  return { date, kickoffTime, round, homeName: matchup.length === 2 ? matchup[0]!.trim() : '', awayName: matchup.length === 2 ? matchup[1]!.trim() : '' }
}

export function normalizeCalendarTeam(value: string) {
  return value.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
    .replace(/\b(?:fc|afc|football club)\b/g, '').replace(/[^\p{L}\p{N}]/gu, '')
}
