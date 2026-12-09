const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { transformSync } = require('../../node_modules/.pnpm/node_modules/esbuild')
const utility = { exports: {} }
vm.runInNewContext(transformSync(fs.readFileSync('app/utils/calendarFixtures.ts', 'utf8'), {
  loader: 'ts', format: 'cjs',
}).code, { module: utility, exports: utility.exports })
const { leagueRoundSerial, calendarFixture, compareCalendarFixture, calendarTimeZone } = utility.exports

test('early round 23 matches start at 221 regardless of the season maximum', () => {
  const used = new Set([1, 2, 120, 250, 380])
  const first = leagueRoundSerial(23, used)
  used.add(first)
  const second = leagueRoundSerial(23, used)
  assert.equal(first, 221)
  assert.equal(second, 222)
  used.add(second)
  assert.equal(leagueRoundSerial(23, used), 223)
})

test('round ranges stay within 0001 to 0380 and skip reserved IDs', () => {
  assert.equal(leagueRoundSerial(1, new Set()), 1)
  assert.equal(leagueRoundSerial(14, new Set([131, 132, 135])), 133)
  assert.equal(leagueRoundSerial(38, new Set()), 371)
  assert.equal(leagueRoundSerial(38, new Set(Array.from({ length: 9 }, (_, i) => 371 + i))), 380)
})

test('invalid or exhausted rounds never spill into another round', () => {
  for (const round of [0, 39, 2.5, NaN]) assert.throws(() => leagueRoundSerial(round, new Set()))
  assert.throws(() => leagueRoundSerial(23, new Set(Array.from({ length: 10 }, (_, i) => 221 + i))), /모두 사용/)
})

test('LaLiga round comes from Jornada, not the early kickoff date', () => {
  const fixture = calendarFixture({ id: 'early', summary: 'FC Barcelona vs Atlético de Madrid',
    description: 'Temporada 2026/2027 - Jornada 23', start: { dateTime: '2026-12-02T20:00:00Z' } })
  assert.equal(fixture.round, '23')
  assert.equal(leagueRoundSerial(Number(fixture.round), new Set()), 221)
})

test('EPL applies the same round ranges and keeps its own prefix', () => {
  const fixture = calendarFixture({ id: 'pl', description: '매치 위크 23' })
  const serial = leagueRoundSerial(Number(fixture.round), new Set([120]))
  assert.equal(serial, 221)
  assert.equal(`20262027eplj2rgn13na28rd2b8q${String(serial).padStart(4, '0')}`, '20262027eplj2rgn13na28rd2b8q0221')
})

function storedMatch(overrides = {}) {
  return { id: '20262027epl0141', homeTeamId: 'E-LI', awayTeamId: 'E-LE',
    date: '2026.12.12', kickoffTime: '15:00', round: 15, matchType: 'league', ...overrides }
}

function calendarEvent(start = '2026-12-12T15:00:00Z') {
  return { id: 'calendar', summary: 'Liverpool 대 Leeds United', description: 'Matchweek 15', start: { dateTime: start } }
}

test('already registered match is compared by teams, not by its GM serial or date format', () => {
  for (const date of ['2026.12.12', '2026-12-12']) {
    const result = compareCalendarFixture(calendarEvent(), 'E-LI', 'E-LE', [storedMatch({ date })])
    assert.equal(result.status, 'registered')
    assert.equal(result.gmId, '20262027epl0141')
  }
})

test('time changes show old values, then become registered after confirmed save', () => {
  const match = storedMatch()
  const event = calendarEvent('2026-12-14T20:00:00Z')
  const result = compareCalendarFixture(event, 'E-LI', 'E-LE', [match])
  assert.equal(result.status, 'changed')
  assert.equal(result.previousDate, '2026.12.12')
  assert.equal(result.previousKickoffTime, '15:00')
  assert.equal(match.date, '2026.12.12')
  Object.assign(match, { date: '2026.12.14', kickoffTime: '20:00' })
  assert.equal(compareCalendarFixture(event, 'E-LI', 'E-LE', [match]).status, 'registered')
  assert.equal(match.id, '20262027epl0141')
})

test('new fixtures stay new; unknown teams, ambiguous matches, round conflicts and TBD need review', () => {
  const event = calendarEvent()
  assert.equal(compareCalendarFixture(event, 'E-LI', 'E-LE', []).status, 'new')
  assert.equal(compareCalendarFixture(event, '', 'E-LE', []).status, 'review')
  assert.equal(compareCalendarFixture(event, 'E-LI', 'E-LE', [storedMatch(), storedMatch({ id: 'other' })]).status, 'review')
  assert.equal(compareCalendarFixture(event, 'E-LI', 'E-LE', [storedMatch({ round: 16 })]).status, 'review')
  assert.equal(compareCalendarFixture({ ...event, start: { date: '2026-12-14' } }, 'E-LI', 'E-LE', [storedMatch()]).status, 'review')
})

test('LaLiga uses Madrid winter/summer time while EPL stays on London time', () => {
  for (const timestamp of ['2026-12-04T20:00:00Z', '2026-08-21T19:00:00Z']) {
    const event = { id: 'time', start: { dateTime: timestamp } }
    assert.equal(calendarFixture(event, calendarTimeZone('LALIGA')).kickoffTime, '21:00')
    assert.equal(calendarFixture(event, calendarTimeZone('EPL')).kickoffTime, '20:00')
  }
})

test('LaLiga comparison does not suggest an hour-early overwrite of correct Spanish time', () => {
  const event = { id: 'la', summary: 'FC Barcelona vs Celta', description: 'Jornada 15', start: { dateTime: '2026-12-05T20:00:00Z' } }
  const match = storedMatch({ id: '20262027LALIGAjpd0141', homeTeamId: 'S-BA', awayTeamId: 'S-CE', date: '2026.12.05', kickoffTime: '21:00' })
  assert.equal(compareCalendarFixture(event, 'S-BA', 'S-CE', [match], calendarTimeZone('LALIGA')).status, 'registered')
})

test('Madrid midnight rollover and time-unknown events preserve the right local date', () => {
  const fixture = calendarFixture({ id: 'late', start: { dateTime: '2026-12-05T23:30:00Z' } }, calendarTimeZone('LALIGA'))
  assert.equal(fixture.date, '2026.12.06')
  assert.equal(fixture.kickoffTime, '00:30')
  const unknown = calendarFixture({ id: 'tbd', start: { date: '2026-12-05' } }, calendarTimeZone('LALIGA'))
  assert.equal(unknown.date, '2026.12.05')
  assert.equal(unknown.kickoffTime, '')
})
