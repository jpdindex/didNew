const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const vue = require('vue')
const { transformSync } = require('../../node_modules/.pnpm/node_modules/esbuild')

function search() {
  const emitted = []
  const source = fs.readFileSync('app/components/TeamSearchSelect.vue', 'utf8').split('<script setup lang="ts">')[1].split('</script>')[0]
  const context = vm.createContext({
    ...vue,
    defineProps: () => vue.reactive({ modelValue: '', searchOnly: true, allowOtherLeague: true,
      teams: [{ id: 'S-BA', name: 'FC Barcelona', nameKr: '바르셀로나', nameFull: 'Futbol Club Barcelona', nameShort: 'BAR' },
        { id: 'E-WO', name: 'Wolves', nameKr: '울버햄튼', nameFull: 'Wolverhampton Wanderers' }] }),
    defineEmits: () => (...args) => emitted.push(args),
  })
  vm.runInContext(transformSync(source + '\nglobalThis.api={focusInput,inputQuery,results,keydown};', { loader: 'ts', format: 'cjs' }).code, context)
  return { ...context.api, emitted }
}

test('focus and empty searches do not expose the whole team list or unregistered option', () => {
  const api = search()
  api.focusInput()
  assert.equal(api.results.value.length, 0)
  api.inputQuery({ target: { value: '   ' } })
  assert.equal(api.results.value.length, 0)
})

test('cross-league club can be found by name, full name, abbreviation or stored ID', () => {
  const api = search()
  for (const value of ['바르셀', 'Barcelona', 'Futbol', 'BAR', 'S-BA']) {
    api.inputQuery({ target: { value } })
    assert.equal(api.results.value[0].id, 'S-BA')
    assert.ok(api.results.value.every(option => !option.special))
  }
  api.keydown({ key: 'Enter', preventDefault() {} })
  assert.ok(api.emitted.some(([event, value]) => event === 'update:modelValue' && value === 'S-BA'))
})

test('only an unmatched nonempty search offers the unregistered destination', () => {
  const api = search()
  api.inputQuery({ target: { value: '없는 구단' } })
  assert.equal(api.results.value.length, 1)
  assert.equal(api.results.value[0].id, '__OTHER_LEAGUE__')
})

test('club classification excludes national/test/placeholders but preserves foreign legacy clubs', () => {
  const module = { exports: {} }
  vm.runInNewContext(transformSync(fs.readFileSync('app/utils/transferTeamOptions.ts', 'utf8'), {
    loader: 'ts', format: 'cjs',
  }).code, { module, exports: module.exports })
  const { isTransferClubTeam } = module.exports
  const types = new Map([['EPL', 'league'], ['LALIGA', 'league'], ['WC2022', 'national'], ['TEST', 'test'], ['UCL', 'cup']])
  for (const team of [{ id: 'GHA1', currentLeagueId: 'WC2022' }, { id: 'TEST2', currentLeagueId: 'TEST' }, { id: '0' }, { id: '0000', currentLeagueId: '000' }]) {
    assert.equal(isTransferClubTeam(team, types), false)
  }
  for (const team of [{ id: 'S-BA', currentLeagueId: 'LALIGA' }, { id: 'E-WO', currentLeagueId: 'EPL' }, { id: 'A-SB', currentLeagueId: 'UCLRBS' }, { id: 'N-AJ', currentLeagueId: 'UCL' }]) {
    assert.equal(isTransferClubTeam(team, types), true)
  }
})
