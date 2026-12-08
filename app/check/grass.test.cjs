const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { transformSync } = require('../../node_modules/.pnpm/node_modules/esbuild')
const moduleValue = { exports: {} }
vm.runInNewContext(transformSync(fs.readFileSync('app/utils/grass.ts', 'utf8'), { loader: 'ts', format: 'cjs' }).code,
  { module: moduleValue, exports: moduleValue.exports })
const { stadiumGrass, stadiumGrassCode } = moduleValue.exports

test('legacy stadium codes retain the seven original grass images and round-trip', () => {
  const expected = [[0, 9], [1, 9], [1, 10], [1, 11], [2, 9], [2, 10], [2, 11]]
  expected.forEach(([pattern, lines], code) => {
    for (const source of [code, String(code)]) {
      const result = stadiumGrass(source)
      assert.equal(result.pattern, pattern)
      assert.equal(result.lines, lines)
      assert.equal(stadiumGrassCode(result.pattern, result.lines), String(code))
    }
  })
  assert.equal(stadiumGrassCode(0, 11), '0')
})

test('missing or invalid stadium grass does not replace the screen fallback', () => {
  for (const invalid of [null, undefined, '', 'grass', '7', -1, 1.5, false, {}, ' 1']) assert.equal(stadiumGrass(invalid), null)
})

function management(email = 'jpdindex@gmail.com') {
  const { ref, computed } = require('vue')
  const source = fs.readFileSync('app/pages/manage/stadium-grass.vue', 'utf8')
  const access = { exports: {} }
  vm.runInNewContext(transformSync(fs.readFileSync('app/utils/managementAccess.ts', 'utf8'), { loader: 'ts', format: 'cjs' }).code,
    { module: access, exports: access.exports })
  const writes = [], documents = new Set(['teams/promoted'])
  const context = vm.createContext({
    ref, computed,
    ...moduleValue.exports, ...access.exports, db: {}, $auth: { currentUser: { uid: 'admin', email } },
    Timestamp: { now: () => 123 }, doc: (_db, ...path) => path.join('/'),
    updateDoc: async (path, data) => writes.push({ path, data }),
    runTransaction: async (_db, run) => run({
      get: async path => ({ exists: () => documents.has(path) }),
      set: (path, data) => writes.push({ path, data }), update: (path, data) => writes.push({ path, data }),
    }),
    grassNotice: { value: '' }, grassCreating: { value: false }, grassFormError: { value: '' },
    grassFormOpen: { value: true }, stadiumRows: ref([]), stadiumNames: { value: new Map() }, grassSearch: ref(''),
    teams: ref([{ id: 'promoted', name: 'Promoted team', currentLeagueId: 'EPL' }]),
    grassForm: { value: { id: 'new-ground', name: 'New Ground', homeTeamId: 'promoted', pattern: 2, lines: 11 } },
  })
  const functions = ['grassActor', 'saveGrass', 'addGrassStadium'].map(name =>
    source.match(new RegExp(`(?:async )?function ${name}\\([\\s\\S]*?\\n}`))[0]).join('\n')
  vm.runInContext(transformSync(functions, { loader: 'ts' }).code, context)
  const selectors = source.slice(source.indexOf('const grassTeams ='), source.indexOf('function grassActor('))
  vm.runInContext(transformSync(selectors + '\nglobalThis.mapping = { filteredGrassTeams, leagues, grassLeagueOptions };', { loader: 'ts' }).code, context)
  return { context, writes, documents }
}

test('only the management account can save shared stadium grass', async () => {
  for (const [email, allowed] of [['jpdindex@gmail.com', true], ['analyst@example.com', false]]) {
    const { context, writes } = management(email)
    const row = { id: 'ground', name: 'Ground', pattern: 2, lines: 10, saving: false, error: '' }
    await context.saveGrass(row)
    assert.equal(writes.length, allowed ? 1 : 0)
    if (allowed) {
      assert.equal(writes[0].path, 'stadiums/ground')
      assert.equal(writes[0].data.surface, '5')
    } else assert.ok(row.error)
  }
})

test('an existing promoted team can register and link a new stadium and grass setting', async () => {
  const { context, writes } = management()
  await context.addGrassStadium()
  assert.equal(writes.length, 2)
  assert.equal(writes[0].path, 'stadiums/new-ground')
  assert.equal(writes[0].data.surface, '6')
  assert.equal(writes[1].path, 'teams/promoted')
  assert.equal(writes[1].data.stadiumId, 'new-ground')
  assert.equal(context.teams.value[0].stadiumId, 'new-ground')
  assert.equal(context.grassFormOpen.value, false)
})

test('duplicate stadium codes are rejected without overwriting existing settings', async () => {
  const { context, writes, documents } = management()
  documents.add('stadiums/new-ground')
  await context.addGrassStadium()
  assert.equal(writes.length, 0)
  assert.ok(context.grassFormError.value)
})

test('registered EPL and La Liga teams appear automatically while other leagues stay hidden', () => {
  const { context } = management()
  context.stadiumRows.value = [{ id: 'orphan', name: 'Unregistered ground', homeTeamId: 'unknown' }]
  assert.equal(context.mapping.filteredGrassTeams.value.length, 1)
  assert.equal(context.mapping.filteredGrassTeams.value[0].team.id, 'promoted')
  assert.equal(context.mapping.filteredGrassTeams.value[0].stadium, undefined)
  context.teams.value.push({ id: 'new-team', name: 'New Team', currentLeagueId: 'LALIGA' })
  context.mapping.leagues.value.push({ id: 'NEW', name: 'New League' })
  assert.equal(context.mapping.filteredGrassTeams.value.length, 2)
  context.teams.value.push({ id: 'russia', name: 'Russia', currentLeagueId: 'WC2018' })
  assert.equal(context.mapping.filteredGrassTeams.value.length, 2)
  assert.deepEqual(Array.from(context.mapping.grassLeagueOptions.value, league => league.id), ['EPL', 'LALIGA'])
})

test('a stadium cannot be added without selecting a registered team', async () => {
  const { context, writes } = management()
  context.grassForm.value.homeTeamId = 'unregistered'
  await context.addGrassStadium()
  assert.equal(writes.length, 0)
  assert.ok(context.grassFormError.value)
})

test('grass management is an independent page and both management templates compile', () => {
  const vue = require('../../node_modules/.pnpm/node_modules/@vue/compiler-sfc')
  const menu = fs.readFileSync('app/pages/manage/index.vue', 'utf8')
  assert.ok(!fs.readFileSync('app/pages/manage/stadium-grass.vue', 'utf8').includes('+ 팀 추가'))
  assert.ok(menu.includes("to: '/manage/stadium-grass'"))
  assert.ok(!fs.readFileSync('app/pages/manage/teams.vue', 'utf8').includes('managementTabs'))
  for (const file of ['app/pages/manage/teams.vue', 'app/pages/manage/stadium-grass.vue']) {
    const parsed = vue.parse(fs.readFileSync(file, 'utf8'), { filename: file })
    assert.deepEqual(parsed.errors, [])
    const script = vue.compileScript(parsed.descriptor, { id: 'grass-route' })
    const template = vue.compileTemplate({ source: parsed.descriptor.template.content, filename: file,
      id: 'grass-route', compilerOptions: { bindingMetadata: script.bindings } })
    assert.deepEqual(template.errors, [])
  }
})
