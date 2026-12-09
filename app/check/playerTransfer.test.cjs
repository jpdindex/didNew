const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { transformSync } = require('../../node_modules/.pnpm/node_modules/esbuild')

function harness(team, contracts = []) {
  const writes = []
  const sdk = {
    collection: (_, ...parts) => ({ path: parts.join('/') }),
    doc: (parent, ...parts) => parts.length ? { path: parts.join('/') } : { id: 'new-contract', path: `${parent.path}/new-contract` },
    getDoc: async () => ({ exists: () => !!team, data: () => team }),
    getDocs: async () => ({ docs: contracts.map(contract => ({ id: contract.id, data: () => contract })) }),
    setDoc: async (reference, data) => { writes.push({ path: reference.path, data }) },
    deleteDoc: async reference => { writes.push({ path: reference.path, deleted: true }) },
    Timestamp: { now: () => 'now' },
  }
  const module = { exports: {} }
  vm.runInNewContext(transformSync(fs.readFileSync('app/utils/playerContracts.ts', 'utf8'), {
    loader: 'ts', format: 'cjs',
  }).code, { module, exports: module.exports, require: name => {
    assert.equal(name, 'firebase/firestore')
    return sdk
  } })
  return { transfer: module.exports.transferPlayer, writes }
}

test('cross-league transfer uses registered Barcelona ID and destination league', async () => {
  const { transfer, writes } = harness({ currentLeagueId: 'LALIGA' }, [{
    id: 'old-contract', teamId: 'E-WO', leagueId: 'EPL', competitionType: 'league', to: null, from: '2022.07.01',
  }])
  await transfer({}, '000000484', '황희찬', { teamId: 'S-BA', leagueId: 'EPL', from: '2026.12.09' })
  const contract = writes.find(write => write.path.endsWith('/new-contract'))
  assert.equal(contract.data.teamId, 'S-BA')
  assert.equal(contract.data.leagueId, 'LALIGA')
  assert.equal(contract.data.fromTeamId, 'E-WO')
  assert.equal(writes.find(write => write.path === 'players/000000484').data.currentTeamId, 'S-BA')
  assert.ok(writes.some(write => write.path === 'teams/S-BA/squad/000000484'))
})

test('missing destination is rejected before closing a contract or writing any data', async () => {
  const { transfer, writes } = harness(null)
  await assert.rejects(transfer({}, '000000484', '황희찬', { teamId: 'made-up-team', leagueId: 'EPL' }), /서버에 등록되지 않은 팀/)
  assert.equal(writes.length, 0)
})

test('same-club number change keeps the existing contract and club ID', async () => {
  const { transfer, writes } = harness({ currentLeagueId: 'EPL' }, [{
    id: 'old-contract', teamId: 'E-WO', leagueId: 'EPL', competitionType: 'league', to: null, from: '2022.07.01',
  }])
  await transfer({}, '000000484', '황희찬', { teamId: 'E-WO', no: '10', pos: 'FW' })
  assert.ok(!writes.some(write => write.path.endsWith('/new-contract')))
  assert.equal(writes.find(write => write.path.endsWith('/old-contract')).data.no, '10')
  assert.equal(writes.find(write => write.path === 'players/000000484').data.currentTeamId, 'E-WO')
})
