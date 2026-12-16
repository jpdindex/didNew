// Run with: node --test app/check/liveRoom.test.cjs
// Exercise the real composables with deterministic transport and IndexedDB.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { transformSync } = require('../../node_modules/.pnpm/node_modules/esbuild')

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function fakeIndexedDB() {
  const rows = new Map()
  let sequence = 0, initialized = false
  return {
    rows,
    open() {
      const request = {}
      const database = {
        createObjectStore() {}, close() {},
        transaction() {
          const transaction = {}
          transaction.objectStore = () => {
            const execute = action => {
              const result = {}
              queueMicrotask(() => {
                try { result.result = action(); transaction.oncomplete?.() }
                catch (error) { transaction.error = error; transaction.onabort?.() }
              })
              return result
            }
            return {
              add: row => execute(() => { const order = ++sequence; rows.set(order, structuredClone({ ...row, order })); return order }),
              put: row => execute(() => { rows.set(row.order, structuredClone(row)); return row.order }),
              getAll: () => execute(() => [...rows.values()].map(row => structuredClone(row))),
              delete: order => execute(() => rows.delete(order)),
            }
          }
          return transaction
        },
      }
      queueMicrotask(() => {
        request.result = database
        if (!initialized) { initialized = true; request.onupgradeneeded?.() }
        request.onsuccess?.()
      })
      return request
    },
  }
}

function load(file, globals, imports = {}) {
  const source = fs.readFileSync(path.resolve(__dirname, '..', file), 'utf8')
  const compiled = transformSync(source, { loader: 'ts', format: 'cjs', target: 'es2022', define: { 'import.meta.client': 'false' } }).code
  const module = { exports: {} }
  vm.runInNewContext(compiled, {
    module, exports: module.exports, require: name => {
      if (name in imports) return imports[name]
      throw new Error(`Unexpected import ${name}`)
    },
    console, Map, Set, Promise, Date, JSON, Error, Object, Number, String, Array,
    ...globals,
  }, { filename: file })
  return module.exports
}

function environment(transport, indexedDB = fakeIndexedDB(), nativeBatch = false, clock = Date) {
  const timers = []
  let serial = 0
  const auth = { currentUser: { uid: 'p' } }
  const globals = {
    indexedDB, AbortSignal, Date: clock,
    crypto: { randomUUID: () => `command-${++serial}` },
    setTimeout: (callback, delay) => { callback.delay = delay; timers.push(callback); return callback }, clearTimeout(callback) {
      const index = timers.indexOf(callback)
      if (index >= 0) timers.splice(index, 1)
    },
    useNuxtApp: () => ({ $auth: auth, $authReady: Promise.resolve() }),
    useBackendApi: () => ({ request: async (url, options = {}) => {
      // Existing single-command server fixtures also emulate the batch API.
      // Batch throughput tests use nativeBatch to inspect the actual envelope.
      if (!nativeBatch && url.endsWith('/commands')) {
        const results = []
        for (const command of JSON.parse(options.body).commands) {
          try {
            const result = await transport(url.replace(/\/commands$/, ''), { ...options, method: 'PUT', body: JSON.stringify(command.request) })
            results.push({ status: 'ack', ...result })
          } catch (error) {
            if (!error.status) throw error
            results.push({ status: 'error', commandId: command.request.commandId, code: error.code, httpStatus: error.status, message: error.message })
          }
        }
        return { results }
      }
      return await transport(url, options)
    } }),
  }
  const storage = load('utils/liveOutbox.ts', globals)
  const composable = load('composables/useLiveRoom.ts', globals, { vue: { reactive: value => value }, '~/utils/liveOutbox': storage })
  return { room: composable.useLiveRoom(), storage, indexedDB, auth, timers, globals }
}

async function settle() { for (let i = 0; i < 40; i++) await Promise.resolve() }

for (const entity of ['record', 'card', 'sub']) for (const keepOtherRecord of [false, true]) test(`queued ${entity} deletion prunes only unsent matching events (keep other: ${keepOtherRecord})`, async () => {
  const held = deferred(), writes = []
  let revision = 0
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 0, roomEpoch: 0 }
    const body = JSON.parse(options.body)
    writes.push(body)
    if (writes.length === 1) await held.promise
    return { commandId: body.commandId, savedRevision: ++revision, roomEpoch: 0 }
  })
  await env.room.observe('m', 'H', 0)
  const kind = entity === 'sub' ? 'setup' : 'draft'
  const scope = entity === 'sub' ? 'substitutions' : entity === 'card' ? 'cards' : 'records'
  const deletedField = entity === 'sub' ? 'deletedSubIds' : entity === 'card' ? 'deletedCardIds' : 'deletedRecordIds'
  const draft = rows => ({ syncScope: scope,
    payload: { records: entity === 'record' ? rows : [], cards: entity === 'card' ? rows : [] },
    clientState: { subs: entity === 'sub' ? rows : [] } })
  const rowsOf = body => entity === 'sub' ? body.clientState.subs : entity === 'card' ? body.payload.cards : body.payload.records
  const first = env.room.submit('m', 'H', kind, draft([{ id: 'in-flight' }]))
  while (!writes.length) await settle()
  const queued = env.room.submit('m', 'H', kind, draft([{ id: 'r' }, ...(keepOtherRecord ? [{ id: 'other' }] : [])]))
  await settle()
  const deletion = env.room.submit('m', 'H', kind, { ...draft([]), [deletedField]: ['r'] })
  await settle()
  held.resolve()
  const results = await Promise.all([first, queued, deletion])
  assert.equal(results[0], true)
  assert.equal(results[1], keepOtherRecord)
  assert.equal(results[2], true)
  assert.deepEqual(rowsOf(writes[0]), [{ id: 'in-flight' }])
  assert.ok(writes.slice(1).every(body => rowsOf(body).every(row => row.id !== 'r')))
  assert.ok(writes.some(body => body[deletedField]?.includes('r')))
  if (keepOtherRecord) assert.ok(writes.some(body => rowsOf(body).some(row => row.id === 'other')))
  assert.equal(env.indexedDB.rows.size, 0)
})

for (const entity of ['record', 'card', 'sub']) test(`confirmed remote ${entity} deletion prunes an unsent edit but preserves an attempted request`, async () => {
  const held = deferred(), writes = []
  let revision = 0
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 0, roomEpoch: 0 }
    const body = JSON.parse(options.body)
    writes.push(body)
    if (writes.length === 1) await held.promise
    return { commandId: body.commandId, savedRevision: ++revision, roomEpoch: 0 }
  })
  await env.room.observe('m', 'H', 0)
  const kind = entity === 'sub' ? 'setup' : 'draft'
  const body = { syncScope: entity === 'sub' ? 'substitutions' : entity === 'card' ? 'cards' : 'records',
    payload: { records: entity === 'record' ? [{ id: 'r' }] : [], cards: entity === 'card' ? [{ id: 'r' }] : [] },
    clientState: { subs: entity === 'sub' ? [{ id: 'r' }] : [] } }
  const deletedField = entity === 'sub' ? 'deletedSubIds' : entity === 'card' ? 'deletedCardIds' : 'deletedRecordIds'
  const first = env.room.submit('m', 'H', kind, body)
  while (!writes.length) await settle()
  const second = env.room.submit('m', 'H', kind, body)
  await settle()
  await env.room.observeDelta('m', 'H', { type: 'delta', revision: 2, roomEpoch: 0, [deletedField]: ['r'] })
  held.resolve()
  assert.deepEqual(await Promise.all([first, second]), [true, false])
  assert.equal(writes.length, 1)
  assert.deepEqual(writes[0].payload, body.payload)
})

test('input preview waits for its current request and only follows up with the latest records', async () => {
  const timers = new Map()
  const requests = []
  let nextTimer = 0
  function runPreviewTimer() {
    const [id, callback] = [...timers.entries()].find(([, fn]) => fn.delay === 120)
    timers.delete(id)
    callback()
  }
  const { useInputPreview } = load('composables/useInputPreview.ts', {
    AbortController,
    reactive: value => value,
    onScopeDispose: () => {},
    setTimeout: (callback, delay) => { timers.set(++nextTimer, Object.assign(callback, { delay })); return nextTimer },
    clearTimeout: id => timers.delete(id),
    useBackendApi: () => ({ request: (_, options) => {
      const response = deferred()
      requests.push({ seconds: JSON.parse(options.body).records[0].halfSeconds, response })
      return response.promise
    } }),
  }, { '~/utils/didLogic': {
    computeAttackPaths: () => ({ paths: [], flags: new Map() }),
    computeBap: () => [],
  } })
  const { schedule, preview } = useInputPreview()
  const records = [{ id: 'r', act: 'P', res: 'O', area: 1, seconds: 1 }]
  schedule(records, 'H1')
  runPreviewTimer()
  for (const seconds of [2, 3]) {
    records[0].seconds = seconds
    schedule(records, 'H1')
  }
  assert.deepEqual(requests.map(item => item.seconds), [1])
  requests[0].response.resolve({ kpis: { TAP: 1 }, flags: {}, paths: [] })
  await settle()
  assert.equal(preview([{ ...records[0], seconds: 1 }], 'H1').source, 'fallback')
  runPreviewTimer()
  assert.deepEqual(requests.map(item => item.seconds), [1, 3])
  requests[1].response.resolve({ kpis: { TAP: 3 }, flags: {}, paths: [] })
  await settle()
  schedule(records, 'H1')
  assert.equal(preview(records, 'H1').kpis.TAP, 3)
  assert.equal(timers.size, 0)
})

test('RAW restore accepts the root receipt when the response also contains lineup setup', async () => {
  let confirmed
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 0, roomEpoch: 0 }
    const body = JSON.parse(options.body)
    return { status: 'ok', commandId: body.commandId, savedRevision: 2, revision: 2,
      payload: { records: [] }, inputSetup: { formationKey: '4-3-3', lineup: [], revision: 1 } }
  })
  assert.equal(await env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true, onConfirmed: response => { confirmed = response } }), true)
  assert.equal(confirmed.savedRevision, 2)
  assert.equal(confirmed.inputSetup.formationKey, '4-3-3')
  assert.equal(env.indexedDB.rows.size, 0)
  assert.equal(env.timers.length, 0)
})

test('restoring RAW hydrates the confirmed response without fetching the complete Draft again', async () => {
  const payload = { gmId: 'm', side: 'A', formationKey: '4-3-3', lineup: [], cards: [], inputMode: '분석', fieldSide: 'left',
    homeScore: 1, awayScore: 2, status: 'final', halves: { H1: { seconds: 2700 }, H2: { seconds: 2700 } },
    records: [{ id: 'raw-1', half: 'H2', halfSeconds: 12, seq: 1, act: 'P', res: 'O', area: 2 }] }
  const { useMatchDraft } = load('composables/useMatchDraft.ts', {
    useBackendApi: () => ({ request: async () => { throw new Error('Unexpected duplicate Draft GET') } }),
    useNuxtApp: () => ({ $auth: { currentUser: { uid: 'p' } } }),
    useLiveRoom: () => ({ submit: async (gmId, side, kind, body, options) => {
      assert.equal(side, 'A')
      options.onConfirmed({ payload, clientState: { restoredFromRaw: true } })
      return true
    } }),
  }, { '~/utils/formationLayout': { assignmentsFromLineup: () => ({}), lineupOrderForSlot: () => 0 } })
  const game = { matchId: 'm', team: 'away', participantRole: 'manager', lifecycleControl: true, recorderLevel: 'advanced' }
  await useMatchDraft().restoreFinalRaw(game)
  assert.equal(game.records.length, 1)
  assert.equal(game.records[0].id, 'raw-1')
  assert.equal(game.records[0].seconds, 12)
})

test('setup writes continue to accept their nested receipt', async () => {
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 0, roomEpoch: 0 }
    const body = JSON.parse(options.body)
    return { inputSetup: { commandId: body.commandId, savedRevision: 1 } }
  })
  assert.equal(await env.room.submit('m', 'H', 'setup', { syncScope: 'setup', payload: { lineup: [] } }), true)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('Edit retries the original RAW restoration after an uncertain response', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 3, roomEpoch: 1 }
    const body = JSON.parse(options.body)
    sent.push(body)
    if (sent.length === 1) throw new Error('response lost')
    return { commandId: body.commandId, savedRevision: 4 }
  })
  assert.equal(await env.room.submit('m', 'H', 'restore', {}), false)
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(await env.room.submit('m', 'H', 'restore', {}), true)
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[1], sent[0])
  assert.equal(env.indexedDB.rows.size, 0)
})

test('RAW restoration exposes permanent rejection and keeps one queued request', async () => {
  let writes = 0
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 3, roomEpoch: 1 }
    writes++
    throw Object.assign(new Error('Only an authorized advanced analyst can restore RAW'), { status: 403, code: 'primary_required' })
  })
  for (let attempt = 0; attempt < 2; attempt++) {
    await assert.rejects(env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true }), /primary_required/)
  }
  assert.equal(writes, 1)
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(env.timers.length, 0)
})

test('RAW restoration exposes server failure while retaining automatic retry', async () => {
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 0, roomEpoch: 0 }
    throw Object.assign(new Error('RAW conversion failed'), { status: 500, code: 'raw_conversion_failed' })
  })
  await assert.rejects(env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true }), /raw_conversion_failed.*RAW conversion failed/)
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(env.timers.length, 1)
})

test('finalization backs off, stops after three attempts, and retries the same request explicitly', async () => {
  let now = 10_000
  let available = false
  const sent = []
  const clock = { now: () => now }
  const transport = async (url, options = {}) => {
    assert.ok(url.endsWith('/finalize'), 'a retry must not reload or save the entire Draft')
    const body = JSON.parse(options.body)
    sent.push(body)
    if (!available) throw Object.assign(new Error('server unavailable'), { status: 500 })
    return { commandId: body.commandId, savedRevision: 8 }
  }
  const env = environment(transport, undefined, false, clock)
  await env.room.observe('m', 'H', 7, 1)
  const attached = await env.room.attach('m', 'H', () => {})
  assert.equal(await env.room.submit('m', 'H', 'finalize', {}), false)
  assert.equal(sent.length, 1)
  assert.equal(attached.status.finalizationPending, true)
  assert.equal(attached.status.finalizationRetryRequired, false)
  assert.equal(env.timers[0].delay, 3_000)
  await env.room.flush('m', 'H')
  assert.equal(sent.length, 1)
  now += 3_000
  env.timers.shift()()
  await new Promise(setImmediate)
  assert.equal(sent.length, 2)
  assert.equal(attached.status.finalizationRetryRequired, false)
  assert.equal(env.timers[0].delay, 10_000)
  now += 10_000
  env.timers.shift()()
  await new Promise(setImmediate)
  assert.equal(sent.length, 3)
  assert.equal(attached.status.phase, 'error')
  assert.equal(attached.status.finalizationRetryRequired, true)
  assert.equal(env.timers.length, 0)

  const reloaded = environment(transport, env.indexedDB, false, clock)
  assert.equal(await reloaded.room.flush('m', 'H'), false)
  assert.equal(sent.length, 3)
  assert.equal(reloaded.timers.length, 0)
  const [resumeFinalize] = await reloaded.room.pending('m', 'H')
  available = true
  assert.equal(await reloaded.room.submit('m', 'H', 'finalize', {}, { resumeFinalize }), true)
  assert.equal(sent.length, 4)
  assert.ok(sent.every(body => JSON.stringify(body) === JSON.stringify(sent[0])))
  assert.equal(env.indexedDB.rows.size, 0)
})

test('lobby keeps automatic finalization in progress and prevents another user submission until retries finish', async () => {
  const { ref } = require('vue')
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
  const fn = source.match(/async function finishMatch\([\s\S]*?\n}/)[0]
  let requests = 0, confirmations = 0
  const context = vm.createContext({
    game: ref({ participantRole: 'primary', recorderLevel: 'advanced', lifecycleControl: true, halfStatus: 'H2_done' }),
    roomStatus: ref({ finalizationPending: false, finalizationRetryRequired: false }),
    lifecycleBusy: ref(false), lifecycleError: ref(''), ensureLobbyHistory: async () => {},
    askConfirm: async () => { confirmations++; return true },
    finalizeAdvanced: async () => {
      requests++
      context.roomStatus.value.finalizationPending = true
      if (requests === 1) throw new Error('retrying in background')
    },
  })
  vm.runInContext(transformSync(fn, { loader: 'ts', format: 'cjs' }).code, context)
  await context.finishMatch()
  assert.equal(context.game.value.halfStatus, 'final')
  assert.equal(context.lifecycleError.value, '')
  await context.finishMatch()
  assert.equal(requests, 1)
  assert.equal(confirmations, 1)
  context.roomStatus.value.finalizationRetryRequired = true
  await context.finishMatch()
  assert.equal(requests, 2)
})

test('finalization validation failure stops immediately and keeps its request for a manual retry', async () => {
  let writes = 0
  const env = environment(async (url, options = {}) => {
    assert.ok(url.endsWith('/finalize'))
    writes++
    throw Object.assign(new Error('invalid Draft'), { status: 422, code: 'finalize_invalid_draft' })
  })
  await env.room.observe('m', 'H', 7, 0)
  await assert.rejects(env.room.submit('m', 'H', 'finalize', {}, { throwOnFailure: true }), /finalize_invalid_draft/)
  assert.equal(await env.room.flush('m', 'H'), false)
  assert.equal(writes, 1)
  assert.equal(env.timers.length, 0)
  assert.equal(env.indexedDB.rows.size, 1)
})

for (const receiptEpoch of [1, undefined]) {
  test(`RAW restore uses the closed room version after a late finalization receipt (${receiptEpoch})`, async () => {
    const writes = []
    const env = environment(async (url, options = {}) => {
      assert.equal(options.method, 'POST')
      const body = JSON.parse(options.body)
      writes.push({ url, body })
      if (url.endsWith('/finalize')) {
        await env.room.observe('m', 'H', 8, 1)
        return { commandId: body.commandId, savedRevision: 8, roomEpoch: receiptEpoch }
      }
      return { commandId: body.commandId, savedRevision: 9, roomEpoch: 1 }
    })
    await env.room.observe('m', 'H', 7, 0)
    assert.equal(await env.room.submit('m', 'H', 'finalize', {}, { throwOnFailure: true }), true)
    await env.room.seed('m', 'H', { revision: 7, roomEpoch: 0 })
    assert.equal(await env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true }), true)
    assert.equal(writes.length, 2)
    assert.ok(writes[1].url.endsWith('/restore-raw'))
    assert.equal(writes[1].body.baseRevision, 8)
    assert.equal(writes[1].body.roomEpoch, 1)
  })
}

test('RAW restore refreshes a rejected stale version without replacing the command ID', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 5, roomEpoch: 2, closed: true }
    const body = JSON.parse(options.body)
    sent.push(body)
    if (body.baseRevision !== 5 || body.roomEpoch !== 2) {
      throw Object.assign(new Error('Reload the server state before restoring RAW'), { status: 409, code: 'draft_conflict' })
    }
    return { commandId: body.commandId, savedRevision: 7 }
  })
  await env.room.observe('m', 'H', 0, 0)
  assert.equal(await env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true }), true)
  assert.equal(sent.length, 2)
  assert.equal(sent[0].commandId, sent[1].commandId)
  assert.equal(sent[1].baseRevision, 5)
  assert.equal(sent[1].roomEpoch, 2)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('previously blocked RAW restore is recovered instead of permanently blocking Edit', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'missing', revision: 5, roomEpoch: 2, closed: true }
    const body = JSON.parse(options.body)
    sent.push(body)
    if (body.baseRevision !== 5) throw Object.assign(new Error('stale restore'), { status: 409, code: 'draft_conflict' })
    return { commandId: body.commandId, savedRevision: 7 }
  })
  const storage = new env.storage.LiveCommandStore()
  await storage.add({ commandId: 'old-restore', key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'restore',
    attempted: true, blocked: 'draft_conflict', request: { commandId: 'old-restore', baseRevision: 0, roomEpoch: 0 } })
  assert.equal(await env.room.submit('m', 'H', 'restore', {}, { throwOnFailure: true }), true)
  assert.equal(sent.length, 2)
  assert.ok(sent.every(body => body.commandId === 'old-restore'))
  assert.equal(env.indexedDB.rows.size, 0)
})

function inputPageEnvironment(resumeHalf = '전반', transport = async () => ({})) {
  const vue = require('vue')
  const text = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const script = text.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1]
  const timers = [], watchers = [], sentRecords = []
  const globals = {
    ...vue, onMounted() {}, onUnmounted() {}, onBeforeRouteLeave() {},
    crypto: require('node:crypto').webcrypto,
    watch: (...args) => { const stop = vue.watch(...args); watchers.push(stop); return stop },
    useRoute: () => ({ query: { matchId: 'm', role: 'assistant', mode: '분석', resumeHalf } }),
    useBackendApi: () => ({ request: transport }),
    useNuxtApp: () => ({ $db: {} }),
    useMatchDraft: () => ({ saveLocal: async () => true }),
    useReturnNavigation: () => () => {},
    setTimeout: (callback, delay) => { const timer = { callback, delay }; timers.push(timer); return timer },
    clearTimeout: timer => { const index = timers.indexOf(timer); if (index >= 0) timers.splice(index, 1) },
    useMatchCollaboration: () => ({
      mergeRemoteRecords: remote => remote, roomStatus: vue.ref(null), markLocalRecords() {}, markLocalCards() {},
      syncStateRecords: async (game, records) => { sentRecords.push(JSON.parse(JSON.stringify(records))); return true },
      syncSetup: async () => true,
    }),
  }
  const state = load('composables/useMatchState.ts', { useState: (key, factory) => vue.ref(factory()) })
  const game = state.useMatchState()
  const formation = load('utils/formationLayout.ts', {})
  Object.assign(game.value, { matchId: 'm', formationKey: '3-4-2-1', participantRole: 'assistant', lifecycleControl: false, seconds: 1000,
    records: Array.from({ length: 8 }, (_, index) => ({ id: `r${index}`, seconds: index * 10, seq: index, half: 'H1', act: 'P', res: 'O', area: 2, posX: 20, posY: 30 })),
  })
  const players = [5, 30, 24, 3, 22, 4, 2, 19, 18, 9, 1].map(no => ({ no: String(no), playerId: `p${no}`, name: `선수 ${no}`, pos: no === 1 ? 'GK' : 'MF' }))
  game.value.squads.home = players
  game.value.assigned = Object.fromEntries(players.map((p, index) => [index === 10 ? 'gk' : `o${index}`, p.playerId]))
  globals.useMatchState = () => game
  const imports = {
    'firebase/firestore': { doc: (_db, ...parts) => parts.join('/'), getDoc: async ref => { const data = await transport(ref); return { data: () => data } } },
    '~/utils/didLogic': load('utils/didLogic.ts', {}), '~/utils/formationLayout': formation,
    '~/utils/grass': load('utils/grass.ts', {}), '~/utils/goalCoordinates': load('utils/goalCoordinates.ts', {}),
    '~/utils/card': load('utils/card.ts', {}),
    '~/utils/matchClock': load('utils/matchClock.ts', {}),
    '~/composables/useInputPreview': { useInputPreview: () => ({ preview: records => ({ flags: new Map(records.map(r => [r.id, { isDap: true }])) }), schedule() {} }) },
  }
  const context = vm.createContext({ ...globals, console, module: { exports: {} }, exports: {}, require: name => {
    if (name in imports) return imports[name]
    throw new Error(`Unexpected page import ${name}`)
  } })
  vm.runInContext(transformSync(script, { loader: 'ts', format: 'cjs', target: 'es2022' }).code, context)
  const api = vm.runInContext('({ clickRecord, pinHistory, followLatestRecords, openPlayerPick, openEdit, startPress, movePress, endPress, cancelPress, stepSeconds, clickPitch, clickAct, records, rows, peekId, historyPinned, anchorSeconds, clockSeconds, seconds, editingId, playerPickFor, outfieldPickAreas, pickGoalkeeper, subPickPlayers, pendingPos, isPrimary, tableEl, errorTimeRows, jumpToErrorTime, jumpedErrorIds })', context)
  const receive = text.match(/applyRecords: \(remoteRecords\) => \{([\s\S]*?)\r?\n    },\r?\n    applyCards/)[1]
  vm.runInContext(`globalThis.receiveRemoteRecords = (remoteRecords) => { const isCurrentSession = () => true; ${receive} }`, context)
  const shots = vm.runInContext('({ clickOuterZone, clickGoalFrame, selectOuterMiss, confirmGoalFrame, applyEdit, cancelEdit, confirmOuterPosition, cancelOuterPosition, pendingOuterResult, pendingShot, editSeconds, stepEditSecond, displayClock, clearPendingEntry })', context)
  const subs = vm.runInContext('({ applyInputSetup, editSub, submitSub, cancelEditSub, editingSubIndex, subOutSlot, subInSlot, subMinute, subSecond })', context)
  const grass = vm.runInContext('({ loadStadiumGrass, grassPattern, grassLines, grassOpen, grassError })', context)
  return { ...api, ...shots, ...subs, ...grass, game, timers, sentRecords, receive: context.receiveRemoteRecords, tick: vue.nextTick,
    enableSaves: () => vm.runInContext('draftReady = true', context),
    dispose: () => { api.cancelPress(); watchers.forEach(stop => stop()) } }
}

function shotPointer(x = 50, y = 20) {
  const rect = { left: 0, top: 0, width: 100, height: 100 }
  return { clientX: x, clientY: y, currentTarget: {
    getBoundingClientRect: () => rect,
    closest: () => ({ getBoundingClientRect: () => rect }),
  } }
}

test('INPUT actions commit on touch-down once, with keyboard and pointer cancellation supported', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const controls = source.slice(source.indexOf('const pressing ='), source.indexOf('function commitShootAct('))
  const vibrations = [], animations = []
  const context = vm.createContext({ ref: value => ({ value }), computed: getter => ({ get value() { return getter() } }),
    navigator: { vibrate: duration => vibrations.push(duration) } })
  vm.runInContext(transformSync(controls, { loader: 'ts' }).code, context)
  let commits = 0
  const pointer = { pointerId: 1, pointerType: 'touch', isPrimary: true, button: 0, clientX: 10, clientY: 10,
    preventDefault() {}, currentTarget: { setPointerCapture() {}, animate: (frames, options) => animations.push(options),
      getBoundingClientRect: () => ({ left: 0, top: 0, right: 100, bottom: 100 }) } }
  for (const key of ['C', 'P', 'K', 'F', 'X', 'B', 'S', 'H', 'R']) {
    const before = commits
    context.pressStart(key, pointer, () => commits++)
    assert.equal(commits, before + 1, `${key} must commit before pointerup`)
    context.pressEnd(key, pointer)
    context.pressKeyboard({ detail: 1 }, () => commits++)
    assert.equal(commits, before + 1, `${key} must not repeat on release/click`)
  }
  context.pressStart('P', { ...pointer, isPrimary: false }, () => commits++)
  context.pressStart('P', { ...pointer, pointerType: 'mouse', button: 2 }, () => commits++)
  assert.equal(commits, 9)
  assert.equal(vibrations.length, 9)
  assert.ok(vibrations.every(duration => duration === 12))
  assert.equal(animations.length, 9)
  context.pressStart('P', pointer, () => commits++)
  context.pressCancel(pointer)
  context.pressStart('K', pointer, () => commits++)
  context.pressEnd('K', pointer)
  assert.equal(commits, 11)
  context.pressKeyboard({ detail: 0 }, () => commits++)
  assert.equal(commits, 12)
  // Blocked vibration or animation cannot prevent a match input.
  context.navigator.vibrate = () => { throw new Error('not supported') }
  const failingAnimation = { ...pointer, currentTarget: { ...pointer.currentTarget, animate() { throw new Error('not supported') } } }
  context.pressStart('P', failingAnimation, () => commits++)
  assert.equal(commits, 13)
  context.pressEnd('P', pointer)
})

test('release INPUT mode commits only inside the button, cancels safely, and remembers the device choice', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const controls = source.slice(source.indexOf('const pressing ='), source.indexOf('function commitShootAct('))
  const preferences = new Map()
  const context = vm.createContext({ ref: value => ({ value }), computed: getter => ({ get value() { return getter() } }),
    localStorage: { getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value) } })
  vm.runInContext(transformSync(controls, { loader: 'ts' }).code, context)
  let commits = 0
  const pointer = { pointerId: 1, pointerType: 'touch', isPrimary: true, button: 0, clientX: 10, clientY: 10,
    preventDefault() {}, currentTarget: { setPointerCapture() {}, getBoundingClientRect: () => ({ left: 0, top: 0, right: 100, bottom: 100 }) } }
  context.setInputTriggerMode('release')
  assert.equal(context.readInputTriggerMode(), 'release')
  for (const key of ['C', 'P', 'K', 'F', 'X', 'B', 'S', 'H', 'R']) {
    const before = commits
    context.pressStart(key, pointer, () => commits++)
    assert.equal(commits, before)
    context.pressEnd(key, pointer)
    assert.equal(commits, before + 1)
    context.pressKeyboard({ detail: 1 }, () => commits++)
    assert.equal(commits, before + 1)
  }
  context.pressStart('P', pointer, () => commits++)
  context.pressEnd('P', { ...pointer, clientX: 150 })
  assert.equal(commits, 9)
  context.pressStart('P', pointer, () => commits++)
  context.pressCancel(pointer)
  context.pressEnd('P', pointer)
  assert.equal(commits, 9)
  context.pressStart('P', pointer, () => commits++)
  context.setInputTriggerMode('press')
  context.pressEnd('P', pointer)
  assert.equal(commits, 9)
  context.pressStart('P', pointer, () => commits++)
  assert.equal(commits, 10)
  context.pressEnd('P', pointer)
  assert.equal(commits, 10)
})

async function flushRecordSaves(env) {
  await env.tick()
  for (const timer of [...env.timers].filter(timer => timer.delay === 80)) {
    env.timers.splice(env.timers.indexOf(timer), 1)
    timer.callback()
  }
  await settle()
}

test('saved second-half records display match time and edits save elapsed seconds', async () => {
  const env = inputPageEnvironment('후반')
  try {
    const record = env.records.value[0]
    Object.assign(record, { half: 'H2', seconds: 913 })
    assert.equal(env.rows.value.find(row => row.id === record.id).time, '60:13')
    env.enableSaves()
    env.openEdit(record.id)
    assert.equal(env.displayClock.value, '60:13')
    env.stepEditSecond(1)
    assert.equal(env.displayClock.value, '60:14')
    env.applyEdit()
    await flushRecordSaves(env)
    assert.equal(env.sentRecords[0][0].seconds, 914)
    assert.equal(env.rows.value.find(row => row.id === record.id).time, '60:14')
  } finally { env.dispose() }
})

for (const zone of ['L', 'R', 'H']) {
  test(`editing shot ${zone} keeps all position adjustments local until Apply`, async () => {
    const env = inputPageEnvironment()
    try {
      const rec = env.records.value[0]
      Object.assign(rec, { act: 'S', isShot: true, res: 'GOAL', shootPosX: 300, shootPosY: 150 })
      await env.tick()
      env.enableSaves()
      env.openEdit(rec.id)
      const before = JSON.stringify(rec)
      for (const x of [10, 20, 30]) {
        env.clickOuterZone(shotPointer(x), zone)
        await flushRecordSaves(env)
        assert.equal(JSON.stringify(rec), before)
        assert.equal(env.sentRecords.length, 0)
      }
      const finalPoint = { ...env.pendingOuterResult.value.point }
      env.editSeconds.value = 12
      env.applyEdit()
      await flushRecordSaves(env)
      assert.equal(env.sentRecords.length, 1)
      assert.equal(env.sentRecords[0].length, 1)
      assert.equal(env.sentRecords[0][0].res, zone)
      assert.equal(rec.shootPosX, finalPoint.x)
      assert.equal(rec.shootPosY, finalPoint.y)
      assert.equal(rec.seconds, 12)
      assert.equal(env.editingId.value, null)
    } finally { env.dispose() }
  })

  test(`new shot ${zone} sends no intermediate coordinates and commits only on Apply`, async () => {
    const env = inputPageEnvironment()
    try {
      env.enableSaves()
      env.clickPitch(shotPointer())
      env.clickAct('S', true)
      await flushRecordSaves(env)
      const rec = env.records.value.find(rec => rec.id === env.pendingShot.value.id)
      env.sentRecords.length = 0
      for (const x of [10, 20, 30]) {
        env.clickOuterZone(shotPointer(x), zone)
        await flushRecordSaves(env)
        assert.equal(rec.res, 'O')
        assert.equal(rec.shootPosX, undefined)
        assert.equal(env.sentRecords.length, 0)
      }
      env.confirmOuterPosition()
      await flushRecordSaves(env)
      assert.equal(rec.res, zone)
      assert.equal(env.sentRecords.length, 1)
      assert.equal(env.sentRecords[0][0].res, zone)
      assert.equal(env.pendingShot.value, null)
    } finally { env.dispose() }
  })
}

test('canceling or leaving a shot discards its unconfirmed outer coordinates', async () => {
  const env = inputPageEnvironment()
  try {
    const rec = env.records.value[0]
    Object.assign(rec, { act: 'S', isShot: true, res: 'L', shootPosX: 50, shootPosY: 100 })
    await env.tick()
    env.enableSaves()
    env.openEdit(rec.id)
    const before = JSON.stringify(rec)
    env.clickOuterZone(shotPointer(), 'H')
    env.cancelEdit()
    await flushRecordSaves(env)
    assert.equal(JSON.stringify(rec), before)
    assert.equal(env.sentRecords.length, 0)
    env.openEdit(rec.id)
    env.applyEdit()
    await flushRecordSaves(env)
    assert.equal(rec.res, 'L')
    assert.equal(rec.shootPosX, 50)
    env.sentRecords.length = 0
    env.clickPitch(shotPointer())
    env.clickAct('S', true)
    await flushRecordSaves(env)
    env.sentRecords.length = 0
    env.clickOuterZone(shotPointer(), 'R')
    env.cancelOuterPosition()
    env.confirmOuterPosition()
    await flushRecordSaves(env)
    assert.equal(env.sentRecords.length, 0)
    assert.equal(env.pendingShot.value !== null, true)
    env.clickOuterZone(shotPointer(), 'H')
    env.clearPendingEntry()
    env.confirmOuterPosition()
    await flushRecordSaves(env)
    assert.equal(env.sentRecords.length, 0)
  } finally { env.dispose() }
})

for (const result of ['LX', 'RX', 'HX', 'B', 'GOAL', 'X']) {
  for (const editing of [false, true]) {
    test(`${result} still commits immediately after an outer preview (${editing ? 'edit' : 'new'})`, async () => {
      const env = inputPageEnvironment()
      try {
        let rec = env.records.value[0]
        if (editing) {
          Object.assign(rec, { act: 'S', isShot: true, res: 'L', shootPosX: 50, shootPosY: 100 })
          await env.tick()
          env.enableSaves()
          env.openEdit(rec.id)
        } else {
          env.enableSaves()
          env.clickPitch(shotPointer())
          env.clickAct('S', true)
          await flushRecordSaves(env)
          rec = env.records.value.find(rec => rec.id === env.pendingShot.value.id)
        }
        env.sentRecords.length = 0
        env.clickOuterZone(shotPointer(), 'H')
        if (['LX', 'RX', 'HX'].includes(result)) env.selectOuterMiss(result)
        else {
          env.clickGoalFrame(shotPointer())
          env.confirmGoalFrame(result)
        }
        await flushRecordSaves(env)
        assert.equal(rec.res, result === 'B' ? 'GB' : result === 'X' ? 'GX' : result)
        assert.equal(env.sentRecords.length, 1)
        assert.equal(env.pendingOuterResult.value, null)
        assert.equal(env.editingId.value, null)
        if (['LX', 'RX', 'HX'].includes(result)) assert.equal(rec.shootPosX, undefined)
      } finally { env.dispose() }
    })
  }
}

test('assistant stays on a historical time and row while live records continue arriving', async () => {
  const env = inputPageEnvironment()
  try {
    env.tableEl.value = { scrollTop: 30, scrollHeight: 900 }
    env.clickRecord('r2')
    assert.equal(env.historyPinned.value, true)
    assert.equal(env.clockSeconds.value, 20)
    env.seconds.value = 1100
    env.receive([...env.records.value, { ...env.records.value[0], id: 'live', seconds: 1100 }])
    await env.tick()
    assert.equal(env.records.value.at(-1).id, 'live')
    assert.equal(env.peekId.value, 'r2')
    assert.equal(env.tableEl.value.scrollTop, 30)
    assert.equal(env.clockSeconds.value, 20)
    env.stepSeconds(1)
    assert.equal(env.clockSeconds.value, 21)
    assert.equal(env.game.value.seconds, 1000)
    const pointer = { currentTarget: { getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100 }) }, clientX: 10, clientY: 20 }
    env.clickPitch(pointer)
    assert.equal(env.historyPinned.value, false)
    assert.equal(env.clockSeconds.value, 1100)
    assert.ok(env.pendingPos.value)
    env.clickAct('P', false)
    assert.ok(env.records.value.some(r => r.seconds === 1100))
    assert.equal(env.records.value.at(-1).seconds, 1100)
    await env.followLatestRecords()
    assert.equal(env.historyPinned.value, false)
    assert.equal(env.clockSeconds.value, 1100)
    assert.equal(env.tableEl.value.scrollTop, 900)
  } finally { env.dispose() }
})

test('Error-Time lists duplicate seconds and jumps to both matching log rows', async () => {
  const env = inputPageEnvironment()
  try {
    env.records.value[2].seconds = 10
    env.records.value[3].seconds = 10
    assert.equal(env.errorTimeRows.value.length, 1)
    assert.equal(env.errorTimeRows.value[0].time, '00:10')
    assert.deepEqual(Array.from(env.errorTimeRows.value[0].ids), ['r1', 'r2', 'r3'])
    const table = { scrollTop: 0, clientHeight: 400,
      querySelector: selector => selector === '.thead' ? { offsetHeight: 40 }
        : { offsetTop: 300, offsetHeight: 40 } }
    env.tableEl.value = table
    env.jumpToErrorTime(env.errorTimeRows.value[0].ids)
    await env.tick()
    await env.tick()
    await new Promise(setImmediate)
    assert.equal(table.scrollTop, 100)
    assert.deepEqual(Array.from(env.jumpedErrorIds.value), ['r1', 'r2', 'r3'])
  } finally { env.dispose() }
})

test('unselected row opens directly on a pen hold, while movement and pointer cancellation do not edit', () => {
  const env = inputPageEnvironment()
  const pointer = { pointerId: 4, isPrimary: true, button: 0, clientX: 10, clientY: 10, currentTarget: { setPointerCapture() {} } }
  try {
    env.clickRecord('r1')
    env.startPress('r3', pointer)
    env.movePress({ ...pointer, clientX: 13 })
    env.timers.find(timer => timer.delay === 500).callback()
    env.endPress('r3', pointer)
    assert.equal(env.editingId.value, 'r3')
    assert.equal(env.peekId.value, null)
    env.startPress('r4', pointer)
    env.movePress({ ...pointer, clientY: 40 })
    env.endPress('r4', pointer)
    assert.equal(env.editingId.value, 'r3')
    env.startPress('r5', pointer)
    env.cancelPress()
    env.endPress('r5', pointer)
    assert.equal(env.editingId.value, 'r3')
  } finally { env.dispose() }
})

test('edited row stays selected through live updates and a new pitch position follows its draft before ACT', async () => {
  const env = inputPageEnvironment()
  try {
    const table = { scrollTop: 0, scrollHeight: 1400, clientHeight: 400,
      querySelector: selector => selector === '.thead' ? { offsetHeight: 40 }
        : { offsetTop: selector.includes('__draft__') ? 1200 : 400, offsetHeight: 40 } }
    env.tableEl.value = table
    env.openEdit('r2')
    env.applyEdit()
    await env.tick()
    await env.tick()
    await new Promise(setImmediate)
    assert.equal(env.peekId.value, 'r2')
    assert.equal(env.historyPinned.value, false)
    assert.equal(env.clockSeconds.value, 1000)
    const savedScroll = table.scrollTop
    env.seconds.value = 1100
    env.receive([...env.records.value, { ...env.records.value[0], id: 'new-live', seconds: 1100 }])
    await env.tick()
    assert.equal(table.scrollTop, savedScroll)
    assert.equal(env.peekId.value, 'r2')
    assert.equal(env.clockSeconds.value, 1100)
    env.clickPitch(shotPointer())
    await env.tick()
    await new Promise(setImmediate)
    assert.equal(env.peekId.value, null)
    assert.equal(env.historyPinned.value, false)
    assert.equal(env.clockSeconds.value, 1100)
    assert.ok(env.pendingPos.value)
    assert.ok(table.scrollTop > savedScroll)
    assert.equal(env.records.value.at(-1).id, 'new-live') // No ACT/result has been entered.
    table.scrollTop = 0
    env.clickPitch(shotPointer(60, 30)) // A replacement draft keeps the same row count.
    await env.tick()
    await new Promise(setImmediate)
    assert.ok(table.scrollTop > savedScroll)
  } finally { env.dispose() }
})

for (const baseline of [true, false]) test(`substitution time edit preserves OUT/IN across a ${baseline ? 'baseline' : 'current'} setup echo`, () => {
  const env = inputPageEnvironment()
  try {
    env.game.value.squads.home.push({ playerId: 'bench', name: 'Bench', no: '99', pos: 'MF' })
    env.game.value.assigned.b0 = 'bench'
    const base = { ...env.game.value.assigned }
    const out = base.o0
    const sub = { id: 's', half: 'H2', seconds: 1517, outPlayer: out, inPlayer: 'bench' }
    env.game.value.subs = [sub]
    env.game.value.assigned = { ...base, o0: 'bench', b0: out }
    const current = { ...env.game.value.assigned }
    env.editSub(0)
    env.applyInputSetup({ formationKey: env.game.value.formationKey, fieldSide: 'left', inputMode: '분석',
      lineupIsBaseline: baseline, subs: [sub], lineup: Object.entries(baseline ? base : current).map(([slot, playerId]) => ({
        slot, playerId, type: slot.startsWith('b') ? 'BENCH' : 'START', order: slot === 'gk' ? 0 : Number(slot.slice(1)) + 1,
      })) })
    assert.equal(env.game.value.assigned[env.subOutSlot.value], out)
    assert.equal(env.game.value.assigned[env.subInSlot.value], 'bench')
    env.subMinute.value = 25
    env.subSecond.value = 10
    env.submitSub()
    assert.equal(env.game.value.subs[0].id, 's')
    assert.equal(env.game.value.subs[0].outPlayer, out)
    assert.equal(env.game.value.subs[0].inPlayer, 'bench')
    assert.equal(env.game.value.subs[0].seconds, 1510)
    assert.ok(Object.entries(env.game.value.assigned).some(([slot, player]) => !slot.startsWith('b') && player === 'bench'))
  } finally { env.dispose() }
})

test('previous substitution ACK preserves the next unsubmitted pair without swapping them', () => {
  const env = inputPageEnvironment('후반')
  try {
    for (const [slot, id] of [['o0', 'haaland'], ['o1', 'semenyo'], ['b0', 'doku'], ['b1', 'ndiaye']]) {
      env.game.value.assigned[slot] = id
      env.game.value.squads.home.push({ playerId: id, name: id, no: '90', pos: 'FW' })
    }
    const base = { ...env.game.value.assigned }
    const first = { id: 'first', half: 'H2', seconds: 1473, outPlayer: 'haaland', inPlayer: 'doku' }
    env.game.value.subs = [first]
    env.game.value.assigned = { ...base, o0: 'doku', b0: 'haaland' }
    env.subOutSlot.value = 'o1'
    env.subInSlot.value = 'b1'
    env.subMinute.value = 24
    env.subSecond.value = 36
    env.applyInputSetup({ formationKey: env.game.value.formationKey, fieldSide: 'left', inputMode: '분석',
      lineupIsBaseline: true, subs: [first], lineup: Object.entries(base).map(([slot, playerId]) => ({
        slot, playerId, type: slot.startsWith('b') ? 'BENCH' : 'START', order: slot === 'gk' ? 0 : Number(slot.slice(1)) + 1,
      })) })
    assert.equal(env.game.value.assigned[env.subOutSlot.value], 'semenyo')
    assert.equal(env.game.value.assigned[env.subInSlot.value], 'ndiaye')
    assert.equal(env.game.value.subs.length, 1)
    assert.ok(Object.entries(env.game.value.assigned).some(([slot, id]) => !slot.startsWith('b') && id === 'semenyo'))
    env.submitSub()
    assert.equal(env.game.value.subs.length, 2)
    assert.equal(env.game.value.subs[0].outPlayer, 'haaland')
    assert.equal(env.game.value.subs[0].inPlayer, 'doku')
    assert.equal(env.game.value.subs[1].outPlayer, 'semenyo')
    assert.equal(env.game.value.subs[1].inPlayer, 'ndiaye')
    assert.equal(env.game.value.subs[1].seconds, 1476)
  } finally { env.dispose() }
})

test('input reads the manager stadium setting directly without a grass API or writes', async () => {
  const reads = []
  const env = inputPageEnvironment('전반', async path => { reads.push(path); return { surface: '3' } })
  try {
    env.game.value.matchSnapshot = { stadiumId: 'ground' }
    await env.loadStadiumGrass()
    assert.equal(env.grassPattern.value, 1)
    assert.equal(env.grassLines.value, 11)
    assert.deepEqual(reads, ['matches/m', 'stadiums/ground'])
    assert.equal(env.game.value.grassLines, 11)
  } finally { env.dispose() }
})

test('input prefers the per-match grass over the stadium setting', async () => {
  const reads = []
  const env = inputPageEnvironment('전반', async path => {
    reads.push(path)
    return path.startsWith('matches/') ? { grassSurface: '5' } : { surface: '3' }
  })
  try {
    env.game.value.matchSnapshot = { stadiumId: 'ground' }
    await env.loadStadiumGrass()
    assert.equal(env.grassPattern.value, 2)
    assert.equal(env.grassLines.value, 10)
    assert.deepEqual(reads, ['matches/m'])
  } finally { env.dispose() }
})

test('formation picker covers each outfield row evenly and isolates the goalkeeper', () => {
  const env = inputPageEnvironment()
  try {
    const areas = env.outfieldPickAreas.value
    assert.deepEqual(Array.from(areas.map(a => a.player.no)), ['9', '19', '18', '3', '22', '4', '2', '5', '30', '24'])
    const widths = [100, 50, 50, 25, 25, 25, 25, 100 / 3, 100 / 3, 100 / 3]
    areas.forEach((area, index) => { assert.equal(area.width, widths[index]); assert.equal(area.height, 25) })
    assert.equal(env.pickGoalkeeper.value.no, '1')
    env.openPlayerPick('r1')
    assert.equal(env.historyPinned.value, true)
    assert.equal(env.anchorSeconds.value, 10)
    const { FORMATIONS, formationPickAreas } = load('utils/formationLayout.ts', {})
    for (const [key, formation] of Object.entries(FORMATIONS)) {
      const targets = formationPickAreas(formation.slots)
      for (let y = 1; y < 100; y += 2) for (let x = 1; x < 100; x += 2) {
        assert.equal(targets.filter(a => x >= a.left && x < a.left + a.width && y >= a.top && y < a.top + a.height).length, 1, `${key} ${x}/${y}`)
      }
    }
  } finally { env.dispose() }
})

for (const slot of ['o9', 'gk']) test(`record-time lineup and enlarged touch targets agree before and after substitution of ${slot}`, () => {
  const env = inputPageEnvironment()
  try {
    const outgoing = env.game.value.assigned[slot]
    env.game.value.squads.home.push({ playerId: 'p99', no: '99', name: '교체 선수', pos: slot === 'gk' ? 'GK' : 'FW' })
    env.game.value.assigned[slot] = 'p99'
    env.game.value.subs = [{ id: 'sub-1', half: 'H1', seconds: 35, outPlayer: outgoing, inPlayer: 'p99' }]
    const selectedTarget = () => slot === 'gk' ? env.pickGoalkeeper.value : env.outfieldPickAreas.value.find(area => area.player.slot.y === 11)?.player

    env.openPlayerPick('r2') // 00:20, before the substitution
    assert.equal(selectedTarget().playerId, outgoing)
    assert.ok(!env.subPickPlayers.value.some(player => player.playerId === 'p99'))

    env.records.value.push({ ...env.records.value[0], id: 'same-time', seconds: 35 })
    env.openPlayerPick('same-time')
    assert.equal(selectedTarget().playerId, outgoing)
    assert.ok(env.subPickPlayers.value.some(player => player.playerId === 'p99' && player.tag === 'IN'))

    env.openPlayerPick('r4') // 00:40, after the substitution
    assert.equal(selectedTarget().playerId, 'p99')
    assert.ok(env.subPickPlayers.value.some(player => player.playerId === outgoing && player.tag === 'OUT'))
  } finally { env.dispose() }
})

test('requested primary role does not override a server-denied lifecycle permission', () => {
  const env = inputPageEnvironment()
  try {
    env.game.value.participantRole = 'primary'
    assert.equal(env.isPrimary.value, false)
    env.stepSeconds(3)
    assert.equal(env.seconds.value, 1000)
    env.game.value.lifecycleControl = true
    assert.equal(env.isPrimary.value, true)
  } finally { env.dispose() }
})

test('room membership updates revoke stale lifecycle authority without removing record access', async () => {
  const env = collaborationEnvironment()
  try {
    await env.collaboration.start(env.game, env.handlers, env.initial)
    await settle()
    env.receive({ type: 'room', room: { primaryUid: 'other', participants: { p: { role: 'assistant' } } } })
    assert.equal(env.game.lifecycleControl, false)
    assert.equal(env.game.participantRole, 'assistant')
    env.receive({ type: 'room', room: { primaryUid: 'p', participants: { p: { role: 'primary' } } } })
    assert.equal(env.game.lifecycleControl, true)
    env.receive({ type: 'room', room: { primaryUid: 'other', participants: {} } })
    assert.equal(env.game.lifecycleControl, false)
  } finally { env.collaboration.stop() }
})

function socketEnvironment() {
  const sockets = [], timers = []
  class Socket {
    static OPEN = 1
    constructor() { this.readyState = 1; this.closes = 0; sockets.push(this) }
    send() {}
    close() { this.closes++; this.readyState = 3; this.onclose?.() }
  }
  const { useBackendApi } = load('composables/useBackendApi.ts', {
    WebSocket: Socket, useRuntimeConfig: () => ({ public: {} }), useState: () => ({ value: 'http://backend' }),
    useNuxtApp: () => ({ $auth: { currentUser: { uid: 'p', getIdToken: async () => 'token' } }, $authReady: Promise.resolve() }),
    window: { setTimeout: (callback, delay) => { const timer = { callback, delay }; timers.push(timer); return timer }, clearTimeout: timer => { const index = timers.indexOf(timer); if (index >= 0) timers.splice(index, 1) } },
  })
  return { api: useBackendApi(), sockets, timers }
}

test('socket authentication tolerates a delayed ready response and closes a failed handshake', async () => {
  const env = socketEnvironment()
  const opened = env.api.openSocket('/live', () => {})
  await settle()
  assert.equal(env.timers[0].delay, 12_000)
  env.sockets[0].onmessage({ data: JSON.stringify({ type: 'ready' }) })
  const transport = await opened
  assert.equal(env.timers.length, 0)
  transport.close()
  const failed = env.api.openSocket('/live', () => {})
  const rejected = assert.rejects(failed, /초과/)
  await settle()
  env.timers[0].callback()
  await rejected
  assert.equal(env.sockets[1].closes, 1)
  env.sockets[1].onmessage({ data: JSON.stringify({ type: 'ready' }) })
  assert.equal(env.sockets[1].closes, 1)
})

test('participant rejection preserves its code and closes the handshake immediately', async () => {
  const env = socketEnvironment()
  const opened = env.api.openSocket('/live', () => {})
  const rejected = assert.rejects(opened, error => error.code === 'participant_required' && error.status === 403)
  await settle()
  env.sockets[0].onmessage({ data: JSON.stringify({ type: 'error', code: 'participant_required', status: 403, message: 'Join the Draft first' }) })
  await rejected
  assert.equal(env.sockets[0].closes, 1)
  assert.equal(env.timers.length, 0)
})

test('rapid same-record edits retain their time, order and local previous values', async () => {
  const gate = deferred(), sent = []
  const env = environment(async (url, options) => {
    const body = JSON.parse(options.body)
    sent.push(body)
    if (sent.length === 1) await gate.promise
    return { commandId: body.commandId, savedRevision: sent.length }
  })
  await env.room.seed('m', 'H', { revision: 0, roomEpoch: 0 })
  const first = env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'r', playerId: 'one' }] } })
  await settle()
  const second = env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'r', playerId: 'two' }] } })
  await settle()
  gate.resolve()
  assert.deepEqual(await Promise.all([first, second]), [true, true])
  assert.equal(sent[1].baseRevision, 0)
  assert.equal(sent[1].edit.before['record:r'].playerId, 'one')
  assert.ok(sent[1].edit.sequence > sent[0].edit.sequence)
  assert.ok(sent[1].edit.changedAtMs >= sent[0].edit.changedAtMs)
})

test('server clock correction and edit metadata survive ACK loss and browser reload unchanged', async () => {
  const sent = [], db = fakeIndexedDB()
  const first = environment(async (url, options) => {
    sent.push(JSON.parse(options.body))
    throw new Error('saved but ACK lost')
  }, db)
  const serverTime = Date.now() + 60_000
  await first.room.seed('m', 'H', { revision: 5, roomEpoch: 0, serverTimeMs: serverTime })
  assert.equal(await first.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'r', playerId: 'mine' }] } }), false)
  assert.ok(Math.abs(sent[0].edit.changedAtMs - serverTime) < 1_000)
  const reloaded = environment(async (url, options) => {
    const body = JSON.parse(options.body); sent.push(body)
    return { commandId: body.commandId, savedRevision: 6 }
  }, db)
  await reloaded.room.seed('m', 'H', { revision: 5, roomEpoch: 0, serverTimeMs: serverTime + 10_000 })
  assert.equal(await reloaded.room.flush('m', 'H'), true)
  assert.deepEqual(sent[0], sent[1])
  assert.equal(db.rows.size, 0)
})

test('unrelated own ACK cannot rebase a queued edit over a peer change', async () => {
  const gate = deferred(), sent = []
  const env = environment(async (url, options) => {
    const body = JSON.parse(options.body)
    sent.push(body)
    if (sent.length === 1) await gate.promise
    return { commandId: body.commandId, savedRevision: 10 + sent.length }
  })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0 })
  const first = env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'other' }] } })
  await settle()
  const second = env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'peer-edited' }] } })
  await settle()
  gate.resolve()
  await Promise.all([first, second])
  assert.equal(sent[1].baseRevision, 5)
  assert.equal(sent[1].edit.before['record:peer-edited'], null)
})

test('persisted old conflict resumes with the original immutable command', async () => {
  const sent = [], env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 7, roomEpoch: 0, payload: { records: [{ id: 'r', playerId: 'peer' }] } }
    const body = JSON.parse(options.body); sent.push(body)
    return { commandId: body.commandId, savedRevision: 8 }
  })
  const storage = new env.storage.LiveCommandStore()
  await storage.add({ commandId: 'old', key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'draft', blocked: 'draft_conflict', attempted: true,
    request: { commandId: 'old', baseRevision: 5, roomEpoch: 0, syncScope: 'records', payload: { records: [{ id: 'r', playerId: 'mine' }] } } })
  const attached = await env.room.attach('m', 'H', () => {})
  await env.room.flush('m', 'H')
  assert.equal(attached.status.phase, 'saved')
  assert.equal(sent[0].commandId, 'old')
  assert.equal(sent[0].baseRevision, 5)
  assert.equal(sent[0].payload.records[0].playerId, 'mine')
  assert.equal(env.indexedDB.rows.size, 0)
})

test('ignored older input acknowledges the canonical server values without dropping newer pending edits', async () => {
  let revision = 7, writes = 0
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision, roomEpoch: 0, payload: { records: [{ id: 'r', playerId: `peer-${revision}` }] } }
    writes++
    const body = JSON.parse(options.body)
    return { commandId: body.commandId, savedRevision: revision + 1, event: { type: 'delta', revision: revision + 1, roomEpoch: 0,
      records: [{ id: 'r', playerId: `peer-${revision}` }] } }
  })
  const storage = new env.storage.LiveCommandStore()
  await storage.add({ commandId: 'old', key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'draft', blocked: 'draft_conflict', attempted: true,
    request: { commandId: 'old', baseRevision: 5, roomEpoch: 0, syncScope: 'records', payload: { records: [{ id: 'r', playerId: 'mine' }] } } })
  const attached = await env.room.attach('m', 'H', () => {})
  await env.room.flush('m', 'H')
  assert.equal(writes, 1)
  assert.equal(env.indexedDB.rows.size, 0)
  assert.equal(attached.status.phase, 'saved')
  assert.equal((await env.room.changedRecords('m', 'H', [{ id: 'r', playerId: 'peer-7' }])).length, 0)
})

test('socket batch ACK loss falls back to HTTP with identical persisted commands', async () => {
  let bridge, frame, httpBody
  const env = environment(async (url, options) => {
    assert.ok(url.endsWith('/commands'))
    httpBody = JSON.parse(options.body)
    return { results: httpBody.commands.map((item, i) => ({ status: 'ack', commandId: item.request.commandId, savedRevision: i + 1 })) }
  }, fakeIndexedDB(), true)
  await env.room.seed('m', 'H', { revision: 0, roomEpoch: 0 })
  const storage = new env.storage.LiveCommandStore()
  for (let i = 0; i < 12; i++) await storage.add({ commandId: `c${i}`, key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'draft',
    request: { commandId: `c${i}`, baseRevision: 0, roomEpoch: 0, syncScope: 'records', payload: { records: [{ id: `r${i}` }] } } })
  bridge = await env.room.bindSocket('m', 'H', value => {
    frame = value
    queueMicrotask(() => bridge.detach(true))
  })
  assert.equal(await env.room.flush('m', 'H'), true)
  assert.equal(frame.command, 'batch')
  assert.deepEqual(JSON.parse(JSON.stringify(frame.commands)), httpBody.commands)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('fifty mixed queued edits drain in three bounded HTTP batches without losing command IDs', async () => {
  let revision = 0
  const batches = [], accepted = []
  const env = environment(async (url, options) => {
    assert.ok(url.endsWith('/commands'))
    const commands = JSON.parse(options.body).commands
    batches.push(commands)
    return { results: commands.map(item => {
      accepted.push(item.request.commandId)
      return { status: 'ack', commandId: item.request.commandId, savedRevision: ++revision }
    }) }
  }, fakeIndexedDB(), true)
  const storage = new env.storage.LiveCommandStore()
  for (let i = 0; i < 50; i++) {
    const kind = i % 4 === 3 ? 'setup' : 'draft'
    const scope = i % 4 === 3 ? 'substitutions' : i % 4 === 2 ? 'cards' : 'records'
    await storage.add({ commandId: `c${i}`, key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind,
      request: { commandId: `c${i}`, baseRevision: 0, roomEpoch: 0, syncScope: scope,
        payload: { records: scope === 'records' ? [{ id: `r${Math.floor(i / 4)}`, playerId: i % 4 ? 'player' : null }] : [],
          cards: scope === 'cards' ? [{ id: `card${i}` }] : [] }, clientState: { subs: scope === 'substitutions' ? [{ id: `sub${i}` }] : [] } } })
  }
  await env.room.seed('m', 'H', { revision: 0, roomEpoch: 0 })
  assert.equal(await env.room.flush('m', 'H'), true)
  assert.deepEqual(batches.map(batch => batch.length), [20, 20, 10])
  assert.deepEqual(accepted, Array.from({ length: 50 }, (_, i) => `c${i}`))
  assert.equal(env.indexedDB.rows.size, 0)
})

test('lost batch ACK retains all commands and retry preserves every ID and request', async () => {
  let lost = true
  const batches = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 18, roomEpoch: 0 }
    const batch = JSON.parse(options.body).commands
    batches.push(batch)
    if (lost) { lost = false; throw new Error('batch committed; ACK lost') }
    return { results: batch.map((item, i) => ({ status: 'ack', commandId: item.request.commandId, savedRevision: i + 1 })) }
  }, fakeIndexedDB(), true)
  const storage = new env.storage.LiveCommandStore()
  for (let i = 0; i < 18; i++) await storage.add({ commandId: `c${i}`, key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'draft',
    request: { commandId: `c${i}`, baseRevision: 0, roomEpoch: 0, syncScope: 'records', payload: { records: [{ id: `r${i}` }] } } })
  await env.room.seed('m', 'H', { revision: 0, roomEpoch: 0 })
  assert.equal(await env.room.flush('m', 'H'), false)
  assert.equal(env.indexedDB.rows.size, 18)
  assert.equal(await env.room.flush('m', 'H'), true)
  assert.deepEqual(batches[0], batches[1])
  assert.equal(env.indexedDB.rows.size, 0)
})

test('same-record and independent queued requests all drain without conflict', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 7, roomEpoch: 0, payload: { records: [] } }
    const body = JSON.parse(options.body)
    if (body.commands) return { results: body.commands.map((item, i) => ({ status: 'ack', commandId: item.request.commandId, savedRevision: 6 + i })) }
    sent.push(body)
    return { commandId: body.commandId, savedRevision: 8 }
  }, fakeIndexedDB(), true)
  const storage = new env.storage.LiveCommandStore()
  for (let i = 0; i < 3; i++) await storage.add({ commandId: `c${i}`, key: 'p:m:H', uid: 'p', gmId: 'm', side: 'H', kind: 'draft',
    request: { commandId: `c${i}`, baseRevision: 5, roomEpoch: 0, syncScope: 'records', payload: { records: [{ id: i < 2 ? 'same' : 'independent' }] } } })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0 })
  assert.equal(await env.room.flush('m', 'H'), true)
  assert.equal(env.indexedDB.rows.size, 0)
  assert.equal(await env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'later-independent' }] } }), true)
  assert.equal(sent[0].payload.records[0].id, 'later-independent')
  assert.equal(env.indexedDB.rows.size, 0)
})

test('rejected event-free state cannot block later ACTs or erase their queue', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { revision: 5, roomEpoch: 0 }
    const command = JSON.parse(options.body)
    sent.push(command)
    if (command.syncScope === 'state') throw Object.assign(new Error('primary only'), { status: 403, code: 'primary_required' })
    return { commandId: command.commandId, savedRevision: 6 }
  })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0 })
  const attached = await env.room.attach('m', 'H', () => {})
  assert.equal(await env.room.submit('m', 'H', 'draft', { syncScope: 'state', payload: { records: [] } }), false)
  assert.equal(await env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'a' }] } }), true)
  assert.equal(sent.length, 2)
  assert.equal(attached.status.phase, 'saved')
  assert.equal(attached.status.error, '')
  assert.equal(attached.status.notice, undefined)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('persisted forbidden state from the old client is removed before replaying ACTs', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { revision: 5, roomEpoch: 0 }
    const command = JSON.parse(options.body); sent.push(command)
    return { commandId: command.commandId, savedRevision: 6 }
  })
  const storage = new env.storage.LiveCommandStore()
  await storage.add({ commandId: 'old-state', uid: 'p', key: 'p:m:H', gmId: 'm', side: 'H', kind: 'draft',
    attempted: true, blocked: 'primary_required', request: { commandId: 'old-state', syncScope: 'state', baseRevision: 5, roomEpoch: 0, payload: { records: [] } } })
  assert.equal(await env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'a' }] } }), true)
  assert.equal(sent.length, 1)
  assert.equal(sent[0].syncScope, 'records')
  assert.equal(env.indexedDB.rows.size, 0)
})

test('seeded online commands use socket ACKs without HTTP reads or writes', async () => {
  let http = 0, revision = 5, bridge
  const frames = []
  const env = environment(async () => { http++; throw new Error('unexpected HTTP') })
  await env.room.seed('m', 'H', { revision, roomEpoch: 0, payload: { records: [] } })
  bridge = await env.room.bindSocket('m', 'H', frame => {
    frames.push(frame)
    if (frame.command === 'batch') {
      queueMicrotask(() => bridge.receive({ type: 'batch_ack', commandId: frame.commandId,
        results: frame.commands.map(item => ({ status: 'ack', commandId: item.request.commandId, savedRevision: ++revision,
          event: { type: 'delta', revision, roomEpoch: 0, records: item.request.payload.records } })) }))
      return
    }
    queueMicrotask(() => bridge.receive({ type: 'mutation', commandId: frame.commandId, savedRevision: ++revision,
      revision, roomEpoch: 0, event: { type: 'delta', revision, roomEpoch: 0, records: frame.request.payload.records } }))
  })
  const attached = await env.room.attach('m', 'H', () => {})
  const first = env.room.submit('m', 'H', 'draft', { payload: { records: [{ id: 'one' }] } })
  const second = env.room.submit('m', 'H', 'draft', { payload: { records: [{ id: 'two' }] } })
  assert.equal(await first, true)
  assert.equal(await second, true)
  assert.equal(http, 0)
  assert.deepEqual(frames.flatMap(frame => frame.commands ? frame.commands.map(item => item.request.payload.records[0].id) : [frame.request.payload.records[0].id]), ['one', 'two'])
  assert.equal(attached.status.phase, 'saved')
  assert.equal(attached.status.pending, 0)
  assert.equal(env.indexedDB.rows.size, 0)
  assert.equal((await env.room.changedRecords('m', 'H', [{ id: 'one' }, { id: 'two' }])).length, 0)
})

test('socket ACK loss retries the same durable command over HTTP', async () => {
  let socketFrame, bridge, httpCommand
  const env = environment(async (url, options) => {
    assert.equal(options.method, 'PUT')
    httpCommand = JSON.parse(options.body)
    return { commandId: httpCommand.commandId, savedRevision: 6, revision: 6 }
  })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0 })
  bridge = await env.room.bindSocket('m', 'H', frame => {
    socketFrame = frame
    queueMicrotask(() => bridge.detach(true))
  })
  assert.equal(await env.room.submit('m', 'H', 'draft', { edit: 'one' }), true)
  assert.equal(httpCommand.commandId, socketFrame.commandId)
  assert.equal(httpCommand.baseRevision, socketFrame.request.baseRevision)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('late baseline cannot replace records confirmed by a newer delta', async () => {
  const env = environment(async () => { throw new Error('unexpected HTTP') })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0, payload: { records: [{ id: 'r', playerId: 'old' }] } })
  await env.room.observeDelta('m', 'H', { revision: 6, roomEpoch: 0, records: [{ id: 'r', playerId: 'new' }] })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0, payload: { records: [{ id: 'r', playerId: 'old' }] } })
  assert.equal((await env.room.changedRecords('m', 'H', [{ id: 'r', playerId: 'new' }])).length, 0)
})

test('outbox keeps lost ACKs, retries the same ID, and preserves edit order', async () => {
  let revision = 0, fail = true
  const sent = [], receipts = new Map()
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision, roomEpoch: 0 }
    const command = JSON.parse(options.body)
    sent.push(command)
    if (!receipts.has(command.commandId)) receipts.set(command.commandId, ++revision)
    if (fail) { fail = false; throw new Error('ACK lost after commit') }
    return { commandId: command.commandId, savedRevision: receipts.get(command.commandId), revision }
  })
  const attached = await env.room.attach('m', 'H', () => {})
  assert.equal(await env.room.submit('m', 'H', 'draft', { label: 'first' }), false)
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(attached.status.phase, 'offline')
  assert.equal(await env.room.submit('m', 'H', 'draft', { label: 'second' }), true)
  assert.deepEqual(sent.map(item => item.label), ['first', 'first', 'second'])
  assert.deepEqual(sent[0].edit, sent[1].edit)
  assert.equal(sent[0].commandId, sent[1].commandId)
  assert.equal(sent[0].baseRevision, sent[1].baseRevision)
  assert.equal(revision, 2)
  assert.equal(env.indexedDB.rows.size, 0)
  assert.equal(attached.status.phase, 'saved')
})

test('saving remains pending until a matching server ACK arrives', async () => {
  const ack = deferred()
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 7, roomEpoch: 0 }
    const command = JSON.parse(options.body)
    await ack.promise
    return { commandId: command.commandId, savedRevision: 8, revision: 8 }
  })
  const attached = await env.room.attach('m', 'H', () => {})
  const saving = env.room.submit('m', 'H', 'draft', {})
  await settle()
  assert.equal(attached.status.phase, 'saving')
  assert.equal(env.indexedDB.rows.size, 1)
  ack.resolve()
  assert.equal(await saving, true)
  assert.equal(attached.status.phase, 'saved')
})

test('mismatched ACK cannot remove a durable command', async () => {
  const env = environment(async (url, options = {}) => options.method
    ? { commandId: 'wrong', savedRevision: 1 } : { status: 'ok', revision: 0 })
  assert.equal(await env.room.submit('m', 'H', 'draft', {}), false)
  assert.equal(env.indexedDB.rows.size, 1)
})

test('conflict blocks replay until explicit adoption of server state', async () => {
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 2, roomEpoch: 0 }
    throw Object.assign(new Error('same input changed'), { status: 409, code: 'draft_conflict' })
  })
  const events = []
  const attached = await env.room.attach('m', 'H', event => events.push(event))
  assert.equal(await env.room.submit('m', 'H', 'draft', {}), false)
  assert.equal(attached.status.phase, 'conflict')
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(env.timers.length, 0)
  await env.room.acceptServer('m', 'H')
  assert.equal(env.indexedDB.rows.size, 0)
  assert.ok(events.some(event => event.acceptServer))
})

test('failed head prevents later edits from being sent out of order', async () => {
  const sent = []
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 0 }
    sent.push(JSON.parse(options.body).label)
    throw new Error('network offline')
  })
  const result = await Promise.all([
    env.room.submit('m', 'H', 'draft', { label: 'one' }),
    env.room.submit('m', 'H', 'draft', { label: 'two' }),
  ])
  assert.deepEqual(result, [false, false])
  assert.ok(sent.length >= 1 && sent.every(edit => edit === 'one'))
  assert.equal(env.indexedDB.rows.size, 2)
})

function collaborationEnvironment(queued = [], snapshotReader) {
  let receive
  let receiveRoom
  const commands = []
  const recoveryTimers = []
  const intervals = []
  const socketState = { opens: 0, closes: 0, frames: [] }
  let now = 0
  const game = { matchId: 'm', team: 'home', records: [], cards: [], subs: [], participantRole: 'primary', lifecycleControl: true }
  const initial = { status: 'ok', gmId: 'm', side: 'H', revision: 5, roomEpoch: 0,
    payload: { gmId: 'm', side: 'H', formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [], records: [{ id: 'r', half: 'H1', halfSeconds: 1, seq: 0, act: 'P', res: 'O', area: 1, playerId: 'server' }], cards: [] }, clientState: {} }
  const status = { phase: 'saved', revision: 5, roomEpoch: 0, pending: 0, participants: {} }
  const globals = {
    shallowRef: value => ({ value }),
    Date: class extends Date { static now() { return now } },
    setTimeout: (callback, delay) => { const timer = { callback, delay }; recoveryTimers.push(timer); return timer },
    clearTimeout: timer => { const index = recoveryTimers.indexOf(timer); if (index >= 0) recoveryTimers.splice(index, 1) },
    setInterval: (callback, delay) => { const timer = { callback, delay }; intervals.push(timer); return timer },
    clearInterval: timer => { const index = intervals.indexOf(timer); if (index >= 0) intervals.splice(index, 1) },
    useNuxtApp: () => ({ $auth: { currentUser: { uid: 'p' } }, $authReady: Promise.resolve() }),
    useBackendApi: () => ({ request: async () => initial, openSocket: async (url, callback, onClose) => {
      receive = callback
      socketState.opens++
      let closed = false
      return { close() { if (!closed) { closed = true; socketState.closes++; onClose?.() } }, send(frame) { socketState.frames.push(frame) } }
    } }),
    useLiveRoom: () => ({ pending: async () => queued, readSnapshot: async () => snapshotReader ? await snapshotReader(initial) : initial, observe() {}, seed() {}, observeDelta() {},
      bindSocket: async () => ({ receive: () => false, detach() {} }), attach: async (id, side, listener) => {
      receiveRoom = listener
      return { status, detach() {} }
    }, submit: async (gmId, side, kind, request) => {
      commands.push({ gmId, side, kind, request })
      return true
    } }),
  }
  const draft = { cloneState: value => structuredClone(value), payloadFromState: value => ({
    ...initial.payload, formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [],
    homeScore: value.homeScore, awayScore: value.awayScore,
    records: value.records.map(record => ({ ...record, halfSeconds: record.seconds })),
    cards: value.cards.map(card => ({ id: card.id, playerId: card.player, half: card.half, halfSeconds: card.seconds, card: card.card })),
  }) }
  const formation = load('utils/formationLayout.ts', {})
  const { useMatchCollaboration } = load('composables/useMatchCollaboration.ts', globals, { '~/composables/useMatchDraft': draft, '~/utils/formationLayout': formation })
  const collaboration = useMatchCollaboration()
  const handlers = {
    applyState: state => Object.assign(game, state),
    applyRecords: records => { game.records = collaboration.mergeRemoteRecords(records, game.records) },
    applyCards: cards => { game.cards = cards },
    applySetup: setup => { game.subs = setup.subs; game.assigned = formation.assignmentsFromLineup(setup.formationKey, setup.lineup) },
  }
  return { game, initial, collaboration, handlers, commands, recoveryTimers, intervals, socketState, advance: ms => { now += ms }, receive: event => receive(event), receiveRoom: event => receiveRoom(event) }
}

for (const source of ['socket', 'socket-error', 'outbox', 'snapshot']) test(`match deletion from ${source} closes input once and stops recovery`, async () => {
  const env = collaborationEnvironment([], async () => { throw Object.assign(new Error('경기가 삭제되었습니다.'), { status: 410, code: 'match_deleted' }) })
  let closed = 0
  const handlers = { ...env.handlers, matchDeleted: () => { closed++ } }
  await env.collaboration.start(env.game, handlers, env.initial); await settle()
  env.receive({ type: 'deleted', gmId: 'another-match', side: 'H' })
  assert.equal(closed, 0)
  if (source === 'socket') env.receive({ type: 'deleted', gmId: 'm', side: 'H' })
  else if (source === 'socket-error') env.receive({ type: 'error', code: 'match_deleted' })
  else if (source === 'outbox') env.receiveRoom({ matchDeleted: true })
  else env.receive({ type: 'resync' })
  await settle()
  assert.equal(closed, 1)
  assert.equal(env.socketState.closes, 1)
  assert.equal(env.recoveryTimers.length, 0)
  assert.equal(env.intervals.length, 0)
  env.receive({ type: 'deleted', gmId: 'm', side: 'H' })
  assert.equal(closed, 1)
})

test('deleted-match offline commands are discarded for both sides without affecting another match', async () => {
  let requests = 0
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 0, roomEpoch: 0 }
    requests++
    if (url.includes('/gone/')) throw Object.assign(new Error('deleted'), { status: 410, code: 'match_deleted' })
    throw new Error('offline')
  })
  for (const match of ['keep', 'gone']) for (const side of ['H', 'A']) await env.room.observe(match, side, 0)
  const body = { syncScope: 'records', payload: { records: [{ id: 'r' }] }, clientState: {} }
  assert.equal(await env.room.submit('keep', 'H', 'draft', body), false)
  assert.equal(await env.room.submit('gone', 'H', 'draft', body), false)
  assert.equal((await env.room.pending('gone', 'H')).length, 0)
  assert.equal((await env.room.pending('gone', 'A')).length, 0)
  assert.equal((await env.room.pending('keep', 'H')).length, 1)
  const before = requests
  assert.equal(await env.room.submit('gone', 'A', 'draft', body), false)
  assert.equal(requests, before)
})

test('deletion discards a queued edit while a previous save is still in flight', async () => {
  const held = deferred()
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 0, roomEpoch: 0 }
    await held.promise
    const command = JSON.parse(options.body)
    return { commandId: command.commandId, savedRevision: 1 }
  })
  await env.room.observe('m', 'H', 0)
  const body = { syncScope: 'records', payload: { records: [{ id: 'r' }] }, clientState: {} }
  const first = env.room.submit('m', 'H', 'draft', body)
  await settle()
  const second = env.room.submit('m', 'H', 'draft', body)
  await settle()
  await env.room.discardMatch('m')
  held.resolve()
  await Promise.all([first, second])
  assert.equal((await env.room.pending('m', 'H')).length, 0)
  assert.equal(await env.room.submit('m', 'H', 'draft', body), false)
})

test('deleted input exits directly to the schedule with a notice and cancels local saves', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const fn = source.match(/function exitDeletedMatch\([\s\S]*?\n}/)[0]
  const cancelled = [], routes = []
  let reset = 0, stopped = 0
  const context = vm.createContext({ disposed: false, leavingToLobby: false, timer: 'clock', draftSaveTimer: 'save', pickSubmitTimer: 'pick',
    dirtyRecordIds: new Set(['r']), clearedRecordPlayerIds: new Set(['r']), closeConfirm() {},
    clearInterval: id => cancelled.push(id), clearTimeout: id => cancelled.push(id),
    stopCollaboration: () => stopped++, resetMatchState: () => reset++, returnTo: route => routes.push(route) })
  vm.runInContext(fn, context)
  context.exitDeletedMatch(); context.exitDeletedMatch()
  assert.deepEqual(cancelled, ['clock', 'save', 'pick'])
  assert.equal(reset, 1); assert.equal(stopped, 1)
  assert.equal(routes[0].path, '/schedule')
  assert.equal(routes[0].query.notice, 'match-deleted')
  assert.equal(context.leavingToLobby, true)
})

for (const repeatResync of [false, true]) for (const action of ['act', 'player', 'delete']) test(`recovery overtaken by a live ACT still restores a missed ${action} without re-entry (repeat resync: ${repeatResync})`, async () => {
  const held = deferred()
  let reads = 0, recovered
  const env = collaborationEnvironment([], async () => ++reads === 1 ? held.promise : recovered)
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  const changed = { ...env.initial.payload.records[0], ...(action === 'act' ? { act: 'K' } : { playerId: 'changed' }) }
  const snapshot = { ...env.initial, revision: 6,
    payload: { ...env.initial.payload, records: action === 'delete' ? [] : [changed] },
    ...(action === 'delete' ? { deletedRecordIds: ['r'] } : {}) }
  env.receive({ type: 'resync' }); await settle()
  // Another recovery notification arrives while the first read is running.
  if (repeatResync) env.receive({ type: 'resync' })
  const newRecord = { ...env.initial.payload.records[0], id: 'new' }
  env.receive({ type: 'mutation', event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0, revision: 7, records: [newRecord] } })
  recovered = { ...snapshot, revision: 7, payload: { ...snapshot.payload, records: [...snapshot.payload.records, newRecord] } }
  held.resolve(snapshot); await settle()
  // Recovery can be coalesced, but must not disappear just because the socket is online.
  for (const timer of [...env.recoveryTimers]) { env.advance(timer.delay); timer.callback(); await settle() }
  assert.equal(reads, 2)
  assert.equal(env.game.records.find(row => row.id === 'new')?.id, 'new')
  if (action === 'delete') assert.equal(env.game.records.some(row => row.id === 'r'), false)
  else assert.equal(env.game.records.find(row => row.id === 'r')[action === 'act' ? 'act' : 'playerId'], action === 'act' ? 'K' : 'changed')
  env.collaboration.stop()
})

test('a solo deletion stays hidden after an ACK without its delta until recovery confirms it', async () => {
  const held = deferred()
  const env = collaborationEnvironment([], async () => held.promise)
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.game.records = []
  await env.collaboration.removeRecord(env.game, 'r')
  const command = { commandId: 'delete', kind: 'draft', request: env.commands.at(-1).request }
  env.receiveRoom({ pendingCommand: command })
  env.receiveRoom({ ackCommand: command, savedRevision: 6 })
  // An old snapshot arriving after the receipt must not resurrect the row.
  env.receive({ type: 'draft', response: env.initial })
  assert.equal(env.game.records.length, 0)
  held.resolve({ ...env.initial, revision: 6, deletedRecordIds: ['r'], payload: { ...env.initial.payload, records: [] } })
  await settle()
  env.receive({ type: 'draft', response: { ...env.initial, revision: 7 } })
  assert.equal(env.game.records.length, 0)
  env.collaboration.stop()
})

test('a resync during a current snapshot is followed up and leaving cancels that recovery', async () => {
  const held = deferred()
  let reads = 0
  const env = collaborationEnvironment([], async () => { reads++; return held.promise })
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.receive({ type: 'resync' }); await settle()
  env.receive({ type: 'resync' })
  held.resolve(env.initial); await settle()
  assert.equal(reads, 1)
  assert.equal(env.recoveryTimers.length, 1)
  env.collaboration.stop()
  assert.equal(env.recoveryTimers.length, 0)
})

for (const rejected of [false, true]) test(`solo deletion ${rejected ? 'rejection releases' : 'delta confirms'} protection without an extra read`, async () => {
  let reads = 0
  const env = collaborationEnvironment([], async initial => { reads++; return initial })
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.game.records = []
  await env.collaboration.removeRecord(env.game, 'r')
  const command = { commandId: 'delete', kind: 'draft', request: env.commands.at(-1).request }
  env.receiveRoom({ pendingCommand: command })
  if (rejected) {
    env.receiveRoom({ rejectedCommand: command })
    env.receive({ type: 'draft', response: env.initial })
    assert.equal(env.game.records.length, 1)
  } else {
    env.receiveRoom({ ackCommand: command, savedRevision: 6,
      event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0, revision: 6, deletedRecordIds: ['r'] } })
    env.receive({ type: 'draft', response: { ...env.initial, revision: 7 } })
    assert.equal(env.game.records.length, 0)
  }
  await settle()
  assert.equal(reads, 0)
  assert.equal(env.recoveryTimers.length, 0)
  env.collaboration.stop()
})

test('confirmed ACT deletion clears a pending local edit and cannot be undone by echoes', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  const stale = { ...env.game.records[0], playerId: 'local-edit' }
  env.game.records = [stale]
  env.collaboration.markLocalRecords([stale])
  env.receive({ type: 'mutation', event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0,
    revision: 6, deletedRecordIds: ['r'] } })
  assert.equal(env.game.records.length, 0)
  env.collaboration.markLocalRecords([stale])
  assert.equal(env.collaboration.mergeRemoteRecords([stale], [stale]).length, 0)
  // A stale autosave ACK must not recreate the deleted ID, even if it has a newer revision.
  env.receiveRoom({ ackCommand: { commandId: 'old', kind: 'draft', request: {} },
    event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0, revision: 7,
      records: [{ ...env.initial.payload.records[0], playerId: 'old' }] } })
  assert.equal(env.game.records.length, 0)
  env.collaboration.stop()
})

test('a recovery snapshot confirms deletion despite a pending local ACT edit', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  const stale = { ...env.game.records[0], playerId: 'local-edit' }
  env.game.records = [stale]
  env.collaboration.markLocalRecords([stale])
  env.receiveRoom({ ...env.initial, revision: 6, deletedRecordIds: ['r'], payload: { ...env.initial.payload, records: [] } })
  assert.equal(env.game.records.length, 0)
  env.collaboration.stop()
})

for (const snapshot of [false, true]) test(`card and substitution deletions clear pending edits and reject stale echoes (snapshot: ${snapshot})`, async () => {
  const env = collaborationEnvironment()
  const lineup = [{ playerId: 'one', slot: 'gk', type: 'START', order: 1 }]
  const card = { id: 'c', half: 'H1', halfSeconds: 1, playerId: 'one', card: 'Y' }
  const sub = { id: 's', half: 'H2', seconds: 1, outPlayer: 'one', inPlayer: 'two' }
  env.initial.payload.cards = [card]
  env.initial.inputSetup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup, subs: [sub], revision: 1 }
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.game.cards[0].player = 'local-edit'
  env.collaboration.markLocalCards(env.game)
  env.game.subs[0].seconds = 2
  await env.collaboration.syncSetup(env.game, 'substitutions')
  if (snapshot) {
    env.receiveRoom({ ...env.initial, revision: 6, deletedCardIds: ['c'],
      payload: { ...env.initial.payload, cards: [] },
      inputSetup: { ...env.initial.inputSetup, revision: 2, subs: [], deletedSubIds: ['s'] } })
  } else {
    env.receive({ type: 'mutation', event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0,
      revision: 6, deletedCardIds: ['c'], deletedSubIds: ['s'] } })
  }
  assert.equal(env.game.cards.length, 0)
  assert.equal(env.game.subs.length, 0)
  env.receiveRoom({ ackCommand: { commandId: 'stale', kind: 'draft', request: {} },
    event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0, revision: 7, cards: [card], subs: [sub] } })
  assert.equal(env.game.cards.length, 0)
  assert.equal(env.game.subs.length, 0)
  env.collaboration.stop()
})

test('a substitution deleted before its add ACK still sends its deletion', async () => {
  const env = collaborationEnvironment()
  env.initial.inputSetup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석',
    lineup: [{ playerId: 'one', slot: 'gk', type: 'START', order: 1 }], subs: [], revision: 1 }
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.game.subs = [{ id: 's', half: 'H2', seconds: 1, outPlayer: 'one', inPlayer: 'two' }]
  await env.collaboration.syncSetup(env.game, 'substitutions')
  env.game.subs = []
  await env.collaboration.syncSetup(env.game, 'substitutions')
  assert.deepEqual(Array.from(env.commands.at(-1).request.deletedSubIds), ['s'])
  env.collaboration.stop()
})

test('unjoined lobby never reads full history or starts polling and upgrades after joining', async () => {
  const env = collaborationEnvironment([], async () => { throw new Error('view-only lobby must not read a Draft') })
  env.game.records = [{ id: 'bootstrap' }]
  try {
    await env.collaboration.start(env.game, { ...env.handlers, readOnly: true })
    await settle()
    assert.equal(env.game.records[0].id, 'bootstrap')
    assert.equal(env.socketState.opens, 0)
    assert.equal(env.commands.length, 0)
    assert.equal(env.intervals.length, 0)
    await env.collaboration.start(env.game, env.handlers, env.initial)
    await settle()
    assert.equal(env.socketState.opens, 1)
    assert.equal(env.game.records[0].id, 'r')
    assert.ok(!env.intervals.some(timer => timer.delay === 2_000))
  } finally { env.collaboration.stop() }
})

test('idle input keeps its socket alive through heartbeats without ACT writes', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  for (let i = 0; i < 120; i++) {
    env.advance(5_000)
    env.intervals.find(timer => timer.delay === 5_000).callback()
    env.receive({ type: 'pong' })
  }
  assert.equal(env.socketState.closes, 0)
  assert.equal(env.commands.length, 0)
  assert.equal(env.socketState.frames.filter(frame => frame.type === 'heartbeat').length, 120)
  env.collaboration.stop()
})

test('background timer suspension gets a heartbeat grace period, then a dead socket reconnects automatically', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  const heartbeat = env.intervals.find(timer => timer.delay === 5_000)
  env.advance(60_000); heartbeat.callback()
  assert.equal(env.socketState.closes, 0)
  assert.equal(env.socketState.frames.at(-1).type, 'heartbeat')
  for (let i = 0; i < 7; i++) { env.advance(5_000); heartbeat.callback() }
  assert.equal(env.socketState.closes, 1)
  const retry = env.recoveryTimers.find(timer => timer.delay === 250)
  assert.ok(retry)
  retry.callback(); await settle()
  assert.equal(env.socketState.opens, 2)
  env.collaboration.stop()
})

test('transient snapshot failure preserves clock and records and retries online without duplicate reads', async () => {
  let reads = 0
  const env = collaborationEnvironment([], async initial => {
    if (++reads === 1) throw Object.assign(new Error('snapshot busy'), { status: 503, code: 'draft_snapshot_busy' })
    return { ...initial, revision: 6 }
  })
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.seconds = 99; env.game.clockStartedAt = 1234
  env.receive({ type: 'resync' }); env.receive({ type: 'resync' })
  await settle()
  assert.equal(reads, 1)
  assert.equal(env.game.records.length, 1)
  assert.equal(env.game.seconds, 99)
  assert.equal(env.game.clockStartedAt, 1234)
  const timer = env.recoveryTimers.find(timer => timer.delay === 500)
  assert.ok(timer)
  env.receive({ type: 'resync' }); await settle()
  assert.equal(reads, 1)
  env.advance(500); env.recoveryTimers.splice(env.recoveryTimers.indexOf(timer), 1); timer.callback(); await settle()
  assert.equal(reads, 2)
  env.collaboration.stop()
  assert.equal(env.recoveryTimers.length, 0)
})

test('shared snapshot reads coalesce and a failed baseline cannot discard queued edits', async () => {
  const gate = deferred()
  let reads = 0, writes = 0
  const env = environment(async (url, options = {}) => {
    if (options.method) { writes++; throw new Error('must not send before recovery') }
    reads++; return await gate.promise
  })
  const first = env.room.readSnapshot('m', 'H'), second = env.room.readSnapshot('m', 'H')
  const pending = env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'local' }] } })
  await settle()
  assert.equal(reads, 1)
  gate.reject(Object.assign(new Error('snapshot busy'), { status: 503, code: 'draft_snapshot_busy' }))
  const results = await Promise.allSettled([first, second, pending])
  assert.equal(results[0].status, 'rejected')
  assert.equal(results[1].status, 'rejected')
  assert.equal(await pending, false)
  assert.equal(env.indexedDB.rows.size, 1)
  assert.equal(writes, 0)
})

test('real page debounce sends assistant ACTs without lifecycle and skips empty state writes', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.participantRole = 'assistant'; env.game.lifecycleControl = false
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const fn = source.match(/function queueDraftSave\([\s\S]*?\n}/)[0]
  let timer
  const dirty = new Set()
  const context = vm.createContext({ game: { value: env.game }, records: { value: env.game.records },
    applyingRemoteDraft: false, disposed: false, draftReady: true, isEditMode: false,
    sharedDraftDirty: false, sharedScoreDirty: false, scoreEditRevision: 0, dirtyRecordIds: dirty, clearedRecordPlayerIds: new Set(), recordSavesInFlight: new Map(), draftSaveTimer: null,
    markLocalRecords: env.collaboration.markLocalRecords, saveToStore() {}, saveLocal: async () => true,
    syncState: env.collaboration.syncState, syncStateRecords: env.collaboration.syncStateRecords,
    setTimeout: fn => { timer = fn; return 1 }, clearTimeout() {} })
  vm.runInContext(transformSync(fn, { loader: 'ts', format: 'cjs' }).code, context)
  context.queueDraftSave(true); assert.equal(timer, undefined); await settle()
  assert.equal(env.commands.length, 0)
  dirty.add('r')
  context.queueDraftSave(true); timer(); await settle()
  assert.equal(env.commands.length, 1)
  assert.equal(env.commands[0].request.syncScope, 'records')
  assert.equal(env.commands[0].request.payload.records[0].id, 'r')
  env.collaboration.stop()
})

test('ordinary primary ACT edits omit state but goal changes still save their score with the record', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial); await settle()
  env.game.homeScore = 0; env.game.awayScore = 0
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const dirty = new Set(), homeScore = { value: 0 }, awayScore = { value: 0 }
  let timer
  const context = vm.createContext({ game: { value: env.game }, records: { value: env.game.records }, homeScore, awayScore, team: { value: 'home' },
    applyingRemoteDraft: false, disposed: false, draftReady: true, isEditMode: false,
    sharedDraftDirty: false, sharedScoreDirty: false, scoreEditRevision: 0, dirtyRecordIds: dirty, clearedRecordPlayerIds: new Set(), recordSavesInFlight: new Map(), draftSaveTimer: null,
    markLocalRecords: env.collaboration.markLocalRecords,
    saveToStore() { env.game.homeScore = homeScore.value; env.game.awayScore = awayScore.value }, saveLocal: async () => true,
    syncStateRecords: env.collaboration.syncStateRecords, setTimeout: callback => { timer = callback; return callback }, clearTimeout() {} })
  const functions = [source.match(/function queueDraftSave\([\s\S]*?\n}/)[0], source.match(/function syncOwnScore\([\s\S]*?\n}/)[0]].join('\n')
  vm.runInContext(transformSync(functions, { loader: 'ts', format: 'cjs' }).code, context)
  for (const [result, scope, score] of [['O', 'records', 0], ['GOAL', 'state_records', 1], ['X', 'state_records', 0]]) {
    env.game.records[0].res = result
    dirty.add('r'); context.queueDraftSave(); context.syncOwnScore(); timer(); await settle()
    assert.equal(env.commands.at(-1).request.syncScope, scope)
    assert.equal(env.commands.at(-1).request.payload.homeScore, score)
  }
  env.game.records = []; env.game.homeScore = 0
  await env.collaboration.removeRecord(env.game, 'r', true)
  assert.equal(env.commands.at(-1).request.syncScope, 'state_records')
  assert.deepEqual(Array.from(env.commands.at(-1).request.deletedRecordIds), ['r'])
  env.collaboration.stop()
})

test('prepared half navigates while the start ACK remains pending', async () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
  const fn = source.match(/async function enterPreparedHalf\([\s\S]*?\n}/)[0]
  const ack = deferred()
  let navigations = 0, writes = 0
  const game = { value: { lifecycleControl: true, halfStatus: 'ready', seconds: 0, clockStartedAt: null } }
  const context = vm.createContext({ game, lifecycleBusy: { value: false }, setupSaved: { value: true },
    restoredEntryPromise: undefined,
    canStart: { value: true }, matchInfoEditMode: { value: false }, lifecycleError: { value: '' },
    preparedInput: { value: { draft: { status: 'ok', sharedState: {} } } },
    syncState: () => { writes++; return ack.promise }, saveLocal: async () => true,
    payloadFromState: game => ({ status: game.halfStatus }), cloneState: game => ({ ...game }),
    didInputQuery: () => ({}), navigateTo: async () => { navigations++ }, lifecycleErrorMessage: error => error.message })
  vm.runInContext(transformSync(fn, { loader: 'ts', format: 'cjs' }).code, context)
  await context.enterPreparedHalf('H1')
  assert.equal(navigations, 1)
  assert.equal(writes, 1)
  assert.equal(game.value.halfStatus, 'H1')
  assert.equal(context.preparedInput.value.draft.payload.status, 'H1')
  ack.resolve(true)
})

for (const primary of [false, true]) test(`finished-half editor stays idle across remote updates (${primary ? 'primary' : 'assistant'})`, async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  env.game.lifecycleControl = primary
  env.game.participantRole = primary ? 'primary' : 'assistant'
  const vueDir = fs.readdirSync(path.resolve(__dirname, '../../node_modules/.pnpm')).find(name => name.startsWith('vue@'))
  const vue = require(path.resolve(__dirname, '../../node_modules/.pnpm', vueDir, 'node_modules/vue'))
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const records = vue.ref(env.game.records), dirty = new Set(), timers = []
  const context = vm.createContext({ records, game: { value: env.game }, disposed: false, draftReady: false,
    applyingRemoteDraft: false, isEditMode: true, sharedDraftDirty: false, sharedScoreDirty: false, scoreEditRevision: 0,
    dirtyRecordIds: dirty, clearedRecordPlayerIds: new Set(), recordSavesInFlight: new Map(), draftSaveTimer: null,
    markLocalRecords: env.collaboration.markLocalRecords, saveToStore() { env.game.records = JSON.parse(JSON.stringify(records.value)) },
    saveLocal: async () => true, syncStateRecords: env.collaboration.syncStateRecords,
    setTimeout: callback => { timers.push(callback); return callback }, clearTimeout() {} })
  vm.runInContext(transformSync(source.match(/function queueDraftSave\([\s\S]*?\n}/)[0], { loader: 'ts', format: 'cjs' }).code, context)
  const stop = vue.watch(records, () => context.queueDraftSave(), { deep: true })
  for (let index = 0; index < 6; index++) {
    records.value = records.value.map(row => ({ ...row }))
    await vue.nextTick()
    if (index === 1) context.draftReady = true
  }
  assert.equal(timers.length, 0)
  assert.equal(env.commands.length, 0)
  dirty.add('r'); records.value[0].playerId = 'edited'
  await vue.nextTick(); timers.shift()(); await settle()
  assert.equal(env.commands.length, 1)
  assert.equal(env.commands[0].request.syncScope, 'records')
  assert.equal(env.commands[0].request.payload.records[0].playerId, 'edited')
  assert.equal(dirty.size, 0)
  await env.collaboration.syncStateRecords(env.game, [], [], false)
  assert.equal(env.commands.length, 1)
  stop(); env.collaboration.stop()
})

test('snapshot echo during a pending record save cannot enqueue the same edit again', async () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const gate = deferred(), dirty = new Set(['r'])
  let timer, writes = 0
  const records = { value: [{ id: 'r', playerId: 'one' }] }
  const context = vm.createContext({ records, game: { value: {} }, disposed: false, draftReady: true,
    applyingRemoteDraft: false, isEditMode: true, sharedDraftDirty: false, sharedScoreDirty: false, scoreEditRevision: 0,
    dirtyRecordIds: dirty, clearedRecordPlayerIds: new Set(), recordSavesInFlight: new Map(), draftSaveTimer: null,
    markLocalRecords() {}, saveToStore() {}, saveLocal: async () => true,
    syncStateRecords: async () => { writes++; return gate.promise },
    setTimeout: callback => { timer = callback; return 1 }, clearTimeout() {} })
  vm.runInContext(transformSync(source.match(/function queueDraftSave\([\s\S]*?\n}/)[0], { loader: 'ts', format: 'cjs' }).code, context)
  context.queueDraftSave(); timer()
  records.value = records.value.map(row => ({ ...row }))
  context.queueDraftSave(); timer()
  assert.equal(writes, 1)
  gate.resolve(true); await settle()
  assert.equal(dirty.size, 0)
})

test('leaving a finished-half editor saves pending records without a lifecycle checkpoint', async () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/DidInput.vue'), 'utf8')
  const writes = [], dirty = new Set(), records = { value: [{ id: 'r', playerId: 'edited' }] }
  let checkpoints = 0, navigations = 0
  const context = vm.createContext({ game: { value: { halfStatus: 'H2', clockStartedAt: null } }, records,
    isEditMode: true, paused: { value: true }, clock: { value: '16:50' }, half: { value: '후반' },
    timer: undefined, draftSaveTimer: undefined, editReturnStatus: 'H2_done',
    dirtyRecordIds: dirty, clearedRecordPlayerIds: new Set(),
    askConfirm: async () => true, clearTimeout() {}, clearInterval() {}, stopCollaboration() {}, saveToStore() {},
    saveLocal: async () => true, saveDraft: async () => { checkpoints++; return true },
    syncStateRecords: async (...args) => { writes.push(args); return true }, goTeamSelection: () => { navigations++ } })
  vm.runInContext(transformSync(source.match(/async function exitToLobby\([\s\S]*?\n}/)[0], { loader: 'ts', format: 'cjs' }).code, context)
  await context.exitToLobby()
  assert.equal(writes.length, 0); assert.equal(checkpoints, 0)
  dirty.add('r')
  await context.exitToLobby()
  assert.equal(writes.length, 1); assert.equal(writes[0][3], false)
  assert.equal(checkpoints, 0); assert.equal(navigations, 2)
})

test('a rejected duplicate setup is removed after a live server rejection', async () => {
  const setup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [], subs: [] }
  const env = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 5, roomEpoch: 0, inputSetup: setup }
    const body = JSON.parse(options.body)
    if (body.syncScope === 'setup') throw Object.assign(new Error('primary only'), { status: 403, code: 'primary_required' })
    return { commandId: body.commandId, savedRevision: 6 }
  })
  await env.room.seed('m', 'H', { revision: 5, roomEpoch: 0 })
  assert.equal(await env.room.submit('m', 'H', 'setup', { syncScope: 'setup', payload: setup, clientState: { subs: [] } }), false)
  assert.equal(await env.room.flush('m', 'H'), true)
  assert.equal(env.indexedDB.rows.size, 0)
})

test('forbidden checkpoint keeps ACT, card and substitution edits durable', async () => {
  for (const event of ['records', 'cards', 'subs']) {
    const setup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [], subs: [] }
    const env = environment(async () => ({ status: 'ok', revision: 5, roomEpoch: 0, inputSetup: setup }))
    const storage = new env.storage.LiveCommandStore()
    await storage.add({ commandId: 'old', uid: 'p', key: 'p:m:H', gmId: 'm', side: 'H', kind: 'draft',
      attempted: true, blocked: 'primary_required', request: { commandId: 'old', syncScope: 'checkpoint', roomEpoch: 0,
        payload: { ...setup, records: event === 'records' ? [{ id: 'r' }] : [], cards: event === 'cards' ? [{ id: 'c' }] : [] },
        clientState: { subs: event === 'subs' ? [{ id: 's', half: 'H2', seconds: 2, outPlayer: 'out', inPlayer: 'in' }] : [] } } })
    assert.equal(await env.room.flush('m', 'H'), false)
    assert.equal(env.indexedDB.rows.size, 1, event)
  }
})

test('lobby bootstrap, locked lineup and assistant changes do not auto-save setup', async () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
  let writes = 0, timer
  const context = vm.createContext({ game: { value: { matchId: 'm', formationKey: '4-3-3', lifecycleControl: true,
    halfStatus: 'H2_done', formationChanges: [] } }, applyingRemoteSetup: false,
    bootstrapApplied: { value: false }, matchInfoEditable: { value: true }, subOpen: { value: false },
    pendingSetupFingerprint: '', appliedSetupFingerprint: '', formationSaveTimer: null, setupEpoch: 0,
    currentSetupFingerprint: () => 'changed', persistCurrentSetup: async () => { writes++; return true },
    setTimeout: callback => { timer = callback; return 1 }, clearTimeout() {} })
  vm.runInContext(transformSync(source.match(/function recordFormationChange\([\s\S]*?\n}/)[0], { loader: 'ts', format: 'cjs' }).code, context)
  context.recordFormationChange(); assert.equal(timer, undefined)
  context.bootstrapApplied.value = true; context.matchInfoEditable.value = false
  context.recordFormationChange(); assert.equal(timer, undefined)
  context.matchInfoEditable.value = true
  context.recordFormationChange(); context.game.value.lifecycleControl = false; timer()
  assert.equal(writes, 0)
  context.game.value.lifecycleControl = true
  context.recordFormationChange(); timer()
  assert.equal(writes, 1)
  const env = collaborationEnvironment()
  env.game.lifecycleControl = false
  assert.equal(await env.collaboration.syncSetup(env.game), false)
  assert.equal(env.commands.length, 0)
  await env.collaboration.syncSetup(env.game, 'substitutions')
  assert.equal(env.commands.length, 1)
  assert.equal(env.commands[0].request.syncScope, 'substitutions')
})

for (const scope of ['setup', 'checkpoint']) for (const changed of [false, true]) {
  test(`legacy rejected ${scope} ${changed ? 'preserves a real edit' : 'removes an unchanged snapshot'}`, async () => {
    const baseline = { status: 'ok', revision: 5, roomEpoch: 0, inputSetup: { formationKey: '4-3-3',
      fieldSide: 'left', inputMode: '분석', lineup: [{ playerId: 'one', slot: 'gk', type: 'START', order: 1 }], subs: [] } }
    const sent = []
    const env = environment(async (url, options = {}) => {
      if (!options.method) return baseline
      const body = JSON.parse(options.body); sent.push(body)
      return { commandId: body.commandId, savedRevision: 6 }
    })
    const storage = new env.storage.LiveCommandStore()
    await storage.add({ commandId: 'old', uid: 'p', key: 'p:m:H', gmId: 'm', side: 'H',
      kind: scope === 'setup' ? 'setup' : 'draft', attempted: true, blocked: 'primary_required',
      request: { commandId: 'old', syncScope: scope, baseRevision: 5, roomEpoch: 0,
        payload: { ...baseline.inputSetup, lineup: [{ ...baseline.inputSetup.lineup[0], playerId: changed ? 'edited' : 'one' }], records: [], cards: [] }, clientState: { subs: [] } } })
    assert.equal(await env.room.submit('m', 'H', 'draft', { syncScope: 'records', payload: { records: [{ id: 'act' }] } }), true)
    assert.equal(await env.room.flush('m', 'H'), !changed)
    assert.equal(sent.length, 1)
    assert.equal(env.indexedDB.rows.size, changed ? 1 : 0)
  })
}

test('peer deltas merge while local input is pending, including reordered independent revisions', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.records[0].playerId = 'local-pending'
  env.collaboration.markLocalRecords(env.game.records)
  const event = (revision, id) => ({ type: 'mutation', event: { type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0,
    revision, records: [{ ...env.initial.payload.records[0], id, playerId: 'peer' }] } })
  env.receive(event(7, 'peer-two'))
  env.receive(event(6, 'peer-one'))
  env.receive(event(6, 'peer-one'))
  assert.deepEqual(Array.from(env.game.records, record => record.id).sort(), ['peer-one', 'peer-two', 'r'])
  assert.equal(env.game.records.find(record => record.id === 'r').playerId, 'local-pending')
  env.collaboration.stop()
})

test('peer batch deltas keep every ACT and the final player edit through duplicate deliveries', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  const delta = (revision, id, playerId) => ({ type: 'delta', gmId: 'm', side: 'H', roomEpoch: 0, revision,
    records: [{ ...env.initial.payload.records[0], id, playerId }] })
  const frame = { type: 'mutation', event: { type: 'batch', events: [delta(6, 'new', null), delta(7, 'other', 'two'), delta(8, 'new', 'one')] } }
  env.receive(frame); env.receive(frame)
  assert.equal(env.game.records.length, 3)
  assert.equal(env.game.records.find(row => row.id === 'new').playerId, 'one')
  assert.equal(env.game.records.find(row => row.id === 'other').playerId, 'two')
  env.collaboration.stop()
})

test('solo pending ACT survives empty snapshots and late player responses', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.records[0].playerId = 'local-new'
  env.collaboration.markLocalRecords(env.game.records)
  env.receive({ type: 'draft', response: { ...env.initial, revision: 6, payload: { ...env.initial.payload, records: [] } } })
  assert.equal(env.game.records.length, 1)
  assert.equal(env.game.records[0].playerId, 'local-new')
  env.receive({ type: 'draft', response: { ...env.initial, revision: 4 } })
  env.receive({ type: 'draft', response: { ...env.initial, revision: 7 } })
  assert.equal(env.game.records[0].playerId, 'local-new')
  env.collaboration.stop()
})

test('solo pending card survives a full Draft with an older card list', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.cards = [{ id: 'c', player: 'one', half: 'H1', seconds: 2, card: 'Y' }]
  env.collaboration.markLocalCards(env.game)
  env.receive({ type: 'draft', response: { ...env.initial, revision: 6 } })
  assert.equal(env.game.cards.length, 1)
  assert.equal(env.game.cards[0].id, 'c')
  env.collaboration.stop()
})

test('an earlier ACK cannot acknowledge a later edit of the same ACT', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  function command(id, player) {
    return { commandId: id, kind: 'draft', request: { syncScope: 'state_records',
      payload: { ...env.initial.payload, records: [{ ...env.initial.payload.records[0], playerId: player }] } } }
  }
  const first = command('one', 'A'), second = command('two', 'B'), third = command('three', 'A')
  for (const edit of [first, second, third]) {
    env.game.records[0].playerId = edit.request.payload.records[0].playerId
    env.collaboration.markLocalRecords(env.game.records)
    env.receiveRoom({ pendingCommand: edit })
  }
  env.receiveRoom({ ...env.initial, revision: 6, payload: first.request.payload, ackCommand: first })
  env.receive({ type: 'draft', response: { ...env.initial, revision: 7, payload: second.request.payload } })
  assert.equal(env.game.records[0].playerId, 'A')
  env.receiveRoom({ ...env.initial, revision: 8, payload: third.request.payload, ackCommand: third })
  env.receive({ type: 'draft', response: { ...env.initial, revision: 9 } })
  assert.equal(env.game.records[0].playerId, 'server')
  env.collaboration.stop()
})

test('reload restores queued ACTs before the first server snapshot is applied', async () => {
  const queued = [{ commandId: 'offline-act', kind: 'draft', request: { roomEpoch: 0, syncScope: 'records',
    payload: { records: [{ id: 'offline', half: 'H1', halfSeconds: 2, seq: 1, act: 'P', res: 'O', area: 1 }] } } }]
  const env = collaborationEnvironment(queued)
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  assert.ok(env.game.records.some(record => record.id === 'offline'))
  assert.ok(env.game.records.some(record => record.id === 'r'))
  env.collaboration.stop()
})

test('remote player clearing is authoritative once local edits are acknowledged', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.receive({ type: 'draft', response: { ...env.initial, revision: 6,
    payload: { ...env.initial.payload, records: [{ ...env.initial.payload.records[0], playerId: null }] } } })
  assert.equal(env.game.records[0].playerId, undefined)
  env.collaboration.stop()
})

test('a fresh client replays its persisted command with the original ID and base revision', async () => {
  const sent = []
  const old = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 3, roomEpoch: 1 }
    sent.push(JSON.parse(options.body))
    throw new Error('connection dropped')
  })
  assert.equal(await old.room.submit('m', 'H', 'draft', { edit: 'offline' }), false)
  const fresh = environment(async (url, options = {}) => {
    if (!options.method) return { status: 'ok', revision: 3, roomEpoch: 1 }
    const command = JSON.parse(options.body)
    sent.push(command)
    return { commandId: command.commandId, savedRevision: 4, revision: 4 }
  }, old.indexedDB)
  await fresh.room.attach('m', 'H', () => {})
  assert.equal(await fresh.room.flush('m', 'H'), true)
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[0], sent[1])
  assert.equal(fresh.indexedDB.rows.size, 0)
})

test('ACT, card, and substitution writes carry only their affected events', async () => {
  const env = collaborationEnvironment()
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.cards = [{ id: 'c', player: 'one', half: 'H1', seconds: 2, card: 'Y' }]
  env.game.subs = [{ id: 's', half: 'H1', seconds: 2, outPlayer: 'one', inPlayer: 'two' }]
  env.game.squads = { home: [{ biography: 'x'.repeat(100000) }], away: [] }
  await env.collaboration.syncStateRecords(env.game, env.game.records)
  await env.collaboration.syncCards(env.game)
  await env.collaboration.syncSetup(env.game, 'substitutions')
  const [act, card, sub] = env.commands.map(item => item.request)
  assert.equal(act.payload.records.length, 1)
  assert.equal(act.payload.cards.length, 0)
  assert.equal(act.clientState.records.length, 0)
  assert.equal(card.payload.records.length, 0)
  assert.equal(card.payload.cards.length, 1)
  assert.equal(sub.payload.records.length, 0)
  assert.equal(sub.payload.cards.length, 0)
  assert.equal(sub.clientState.subs.length, 1)
  assert.equal(act.clientState.squads, undefined)
  assert.equal(sub.clientState.squads, undefined)
  assert.ok(JSON.stringify(act).length < 10000)
  env.collaboration.stop()
})

test('pending substitution survives an older setup snapshot', async () => {
  const env = collaborationEnvironment()
  env.initial.inputSetup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [{ playerId: 'one', type: 'START', slot: 'gk', order: 1 }], subs: [], revision: 1 }
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.game.subs = [{ id: 's', half: 'H1', seconds: 2, outPlayer: 'one', inPlayer: 'two' }]
  await env.collaboration.syncSetup(env.game, 'substitutions')
  env.receive({ type: 'setup', gmId: 'm', side: 'H', setup: { ...env.initial.inputSetup, revision: 2 } })
  assert.equal(env.game.subs.length, 1)
  assert.equal(env.game.subs[0].id, 's')
  env.collaboration.stop()
})

test('another analyst checkpoint cannot replace route identity or grant primary authority', () => {
  const globals = { useBackendApi: () => ({ request() {} }), useLiveRoom: () => ({}) }
  const { useMatchDraft } = load('composables/useMatchDraft.ts', globals, {
    '~/utils/formationLayout': { assignmentsFromLineup: () => ({}), lineupOrderForSlot: () => 0 },
  })
  const game = { matchId: 'm', team: 'home', participantRole: 'assistant', lifecycleControl: false,
    participantName: 'Assistant', recorderLevel: 'basic', squads: { home: [], away: [] }, assigned: {}, cards: [], subs: [], records: [] }
  const checkpoint = { ...game, matchId: 'different', team: 'away', participantRole: 'primary', lifecycleControl: true, recorderLevel: 'advanced' }
  const payload = { gmId: 'm', side: 'H', formationKey: '4-3-3', lineup: [], records: [], cards: [],
    inputMode: '분석', fieldSide: 'left', homeScore: 0, awayScore: 0, status: 'H1', halves: { H1: { seconds: 1 }, H2: { seconds: 0 } } }
  useMatchDraft().hydrate(game, payload, checkpoint)
  assert.equal(game.matchId, 'm')
  assert.equal(game.team, 'home')
  assert.equal(game.participantRole, 'assistant')
  assert.equal(game.lifecycleControl, false)
  assert.equal(game.recorderLevel, 'basic')
})

test('draft recovery preserves resolved match-date numbers over a stale roster checkpoint', () => {
  const globals = { useBackendApi: () => ({ request() {} }), useLiveRoom: () => ({}) }
  const { useMatchDraft } = load('composables/useMatchDraft.ts', globals, {
    '~/utils/formationLayout': { assignmentsFromLineup: () => ({}), lineupOrderForSlot: () => 0 },
  })
  const fresh = { home: [{ playerId: 'P', no: '52', name: 'Proctor', pos: 'GK' }], away: [] }
  const game = { matchId: 'm', team: 'home', squads: fresh, assigned: {}, cards: [], subs: [], records: [] }
  const checkpoint = { ...game, squads: { home: [{ playerId: 'P', no: '78' }], away: [] } }
  const payload = { gmId: 'm', side: 'H', formationKey: '4-3-3', lineup: [], records: [], cards: [],
    inputMode: '분석', fieldSide: 'left', homeScore: 0, awayScore: 0, status: 'H1', halves: { H1: { seconds: 0 } } }
  useMatchDraft().hydrate(game, payload, checkpoint)
  assert.equal(game.squads.home[0].no, '52')
  assert.equal(game.squads, fresh)
})

test('empty setup cannot erase players or block the subsequent populated setup revision', async () => {
  const env = collaborationEnvironment()
  const lineup = [{ playerId: 'one', type: 'START', slot: 'gk', order: 1 }, { playerId: 'two', type: 'BENCH', slot: 'b0', order: 1 }]
  env.initial.inputSetup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup, subs: [], revision: 1 }
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  env.receive({ type: 'setup', gmId: 'm', side: 'H', setup: { ...env.initial.inputSetup, lineup: [], revision: 99 } })
  assert.equal(env.game.assigned.gk, 'one')
  assert.equal(env.game.assigned.b0, 'two')
  env.receive({ type: 'setup', gmId: 'm', side: 'H', setup: { ...env.initial.inputSetup, lineup: [{ ...lineup[0], playerId: 'corrected' }, lineup[1]], revision: 2 } })
  assert.equal(env.game.assigned.gk, 'corrected')
  env.collaboration.stop()
})

test('durable Draft lineup restores a cleared screen when setup lineup is empty', async () => {
  const env = collaborationEnvironment()
  env.initial.payload.lineup = [{ playerId: 'one', type: 'START', slot: 'gk', order: 1 }, { playerId: 'two', type: 'BENCH', slot: 'b0', order: 1 }]
  env.initial.inputSetup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', lineup: [], subs: [], revision: 1 }
  await env.collaboration.start(env.game, env.handlers, env.initial)
  await settle()
  assert.equal(env.game.assigned.gk, 'one')
  assert.equal(env.game.assigned.b0, 'two')
  env.collaboration.stop()
})

for (const removedSlot of ['o9', 'gk', 'b1']) test(`lineup removal preserves ${removedSlot} as empty and keeps recorded players on both pages`, () => {
  const formation = load('utils/formationLayout.ts', {})
  const original = { gk: 'keeper', ...Object.fromEntries(formation.orderedOutfieldSlotIds('4-3-3').map((slot, index) => [slot, `p${index}`])), b0: 'bench0', b1: 'bench1', b2: 'bench2' }
  const squad = Object.values(original).map(playerId => ({ playerId, no: playerId, name: playerId, pos: playerId === 'keeper' ? 'GK' : 'MF' }))
  const savedRecord = { id: 'act-before-lineup-edit', half: 'H1', seconds: 10, seq: 1, act: 'P', res: 'O', area: 1, playerId: original[removedSlot] }
  for (const file of ['TeamSelection.vue', 'DidInput.vue']) {
    const game = { value: { formationKey: '4-3-3', assigned: { ...original }, subs: [], side: 'left', inputMode: '분석', records: [savedRecord] } }
    const source = fs.readFileSync(path.resolve(__dirname, '../pages', file), 'utf8')
    const lobby = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
    const draft = fs.readFileSync(path.resolve(__dirname, '../composables/useMatchDraft.ts'), 'utf8')
    const functions = [lobby.match(/function removeFromSlot\([\s\S]*?\n}/)[0], draft.match(/function assignedLineup\([\s\S]*?\n}/)[0], source.match(/function applyInputSetup\([\s\S]*?\n}/)[0]].join('\n')
    const context = vm.createContext({ game, ...formation, matchInfoEditable: { value: true }, activeSlot: { value: null },
      editingSubIndex: { value: null }, subOutSlot: { value: null }, subInSlot: { value: null }, HALF_ORDER: { H1: 0, H2: 1 }, appliedSetupRevision: -1,
      pendingSetupFingerprint: '', setupFingerprint: value => JSON.stringify(value), nextTick: callback => callback() })
    vm.runInContext(transformSync(functions, { loader: 'ts', format: 'cjs' }).code, context)
    context.removeFromSlot(removedSlot)
    const expected = { ...original }; delete expected[removedSlot]
    const lineup = context.assignedLineup(game.value, squad)
    context.applyInputSetup({ formationKey: '4-3-3', lineup, subs: [], fieldSide: 'left', inputMode: '분석', revision: 2 })
    assert.deepEqual({ ...game.value.assigned }, expected, file)
    assert.equal(game.value.records[0], savedRecord, file)
    assert.equal(game.value.records[0].playerId, original[removedSlot], file)
  }
})

test('legacy lineup lanes still restore by their independent saved order', () => {
  const formation = load('utils/formationLayout.ts', {})
  const slots = formation.orderedOutfieldSlotIds('4-3-3')
  const lineup = [{ playerId: 'keeper', type: 'START', slot: 'GK', pos: 'GK', order: 1 },
    ...slots.map((slot, index) => ({ playerId: `p${index}`, type: 'START', slot: 'START', order: index + 1 })),
    { playerId: 'bench', type: 'BENCH', slot: 'BENCH', order: 1 }]
  assert.deepEqual({ ...formation.assignmentsFromLineup('4-3-3', lineup) },
    { gk: 'keeper', ...Object.fromEntries(slots.map((slot, index) => [slot, `p${index}`])), b0: 'bench' })
})

test('both pages retain starter and bench choices when an empty setup arrives', () => {
  const formation = load('utils/formationLayout.ts', {})
  const lineup = [{ playerId: 'gk', type: 'START', slot: 'gk', order: 1 },
    ...Array.from({ length: 10 }, (_, index) => ({ playerId: `p${index}`, type: 'START', slot: `o${index}`, order: index + 1 })),
    { playerId: 'bench', type: 'BENCH', slot: 'b0', order: 1 }]
  for (const file of ['DidInput.vue', 'TeamSelection.vue']) {
    const source = fs.readFileSync(path.resolve(__dirname, '../pages', file), 'utf8')
    const fn = source.match(/function applyInputSetup\([\s\S]*?\n}/)[0]
    const compiled = transformSync(fn, { loader: 'ts', format: 'cjs' }).code
    const game = { value: { formationKey: '4-3-3', assigned: {}, subs: [], side: 'left', inputMode: '분석' } }
    const context = vm.createContext({ game, ...formation, editingSubIndex: { value: null }, subOutSlot: { value: null }, subInSlot: { value: null }, HALF_ORDER: { H1: 0, H2: 1 }, appliedSetupRevision: -1,
      pendingSetupFingerprint: '', setupFingerprint: value => JSON.stringify(value), nextTick: callback => callback() })
    vm.runInContext(compiled, context)
    context.applyInputSetup({ formationKey: '4-3-3', lineup, subs: [], fieldSide: 'left', inputMode: '분석', revision: 1 })
    const before = JSON.stringify(game.value.assigned)
    context.applyInputSetup({ formationKey: '4-4-2', lineup: [], subs: [], fieldSide: 'right', inputMode: '분석', revision: 99, forceApply: true })
    assert.equal(JSON.stringify(game.value.assigned), before, file)
    assert.equal(game.value.formationKey, '4-3-3', file)
    assert.equal(Object.keys(game.value.assigned).filter(id => !id.startsWith('b')).length, 11)
    assert.equal(Object.keys(game.value.assigned).filter(id => id.startsWith('b')).length, 1)
  }
})

test('halftime lobby substitution starts at H2 00:01, displayed as 45:01', () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
  const fn = source.slice(source.indexOf('function subMoment()'), source.indexOf('/** Submit:', source.indexOf('function subMoment()')))
  const game = { value: { halfStatus: 'H1_done', seconds: 2822 } }
  const context = vm.createContext({ game })
  vm.runInContext(transformSync(fn, { loader: 'ts' }).code, context)
  const moment = context.subMoment()
  assert.equal(moment.half, 'H2')
  assert.equal(moment.seconds, 1)
  const module = { exports: {} }
  vm.runInNewContext(transformSync(fs.readFileSync(path.resolve(__dirname, '../utils/matchClock.ts'), 'utf8'), {
    loader: 'ts', format: 'cjs',
  }).code, { module, exports: module.exports })
  assert.equal(module.exports.formatMatchClock(moment.seconds, moment.half), '45:01')
})

function halfEntryEnvironment({ baseline = false, delayed = false, differentPeerSetup = false } = {}) {
  const vueDir = fs.readdirSync(path.resolve(__dirname, '../../node_modules/.pnpm')).find(name => name.startsWith('vue@'))
  const vue = require(path.resolve(__dirname, '../../node_modules/.pnpm', vueDir, 'node_modules/vue'))
  const formation = load('utils/formationLayout.ts', {})
  const source = fs.readFileSync(path.resolve(__dirname, '../pages/TeamSelection.vue'), 'utf8')
  const game = vue.ref({ matchId: 'm', team: 'home', halfStatus: 'H1_done', participantRole: 'manager', lifecycleControl: true,
    formationKey: '4-3-3', side: 'left', inputMode: '분석', assigned: { gk: 'keeper', o7: 'in', b0: 'out' },
    squads: { home: [], away: [] }, grassPattern: 'stripes', grassLines: 6,
    // Deliberately different key order from a normalized server substitution.
    subs: [{ inPlayer: 'in', outPlayer: 'out', seconds: 42, half: 'H1', id: 's' }] })
  const setup = { formationKey: '4-3-3', fieldSide: 'left', inputMode: '분석', revision: 2, lineupIsBaseline: true,
    lineup: [{ playerId: 'keeper', slot: 'gk', type: 'START', order: 1 },
      { playerId: baseline ? 'out' : 'in', slot: 'o7', type: 'START', order: 1 },
      { playerId: baseline ? 'in' : 'out', slot: 'b0', type: 'BENCH', order: 1 }],
    subs: [{ id: 's', half: 'H1', seconds: 42, outPlayer: 'out', inPlayer: 'in' }] }
  const gate = deferred()
  let navigations = 0
  let persists = 0
  const context = vm.createContext({ ...vue, ...formation, game, HALF_ORDER: { H1: 0, H2: 1 },
    appliedSetupRevision: -1, pendingSetupFingerprint: '', appliedSetupFingerprint: '', applyingRemoteSetup: false,
    lifecycleBusy: vue.ref(false), lifecycleError: vue.ref(''), bootstrapApplied: vue.ref(true), canStart: vue.ref(true), matchInfoEditMode: vue.ref(false),
    preparedInput: vue.ref(null), savedEntryFingerprint: vue.ref(''), restoredSetupSaved: vue.ref(false), restoredEntryPromise: undefined,
    requestedRole: 'primary', formationSaveTimer: undefined,
    preloadRouteComponents: async () => {}, clearTimeout() {},
    ensureLobbyHistory: async () => {},
    ensureLobbyParticipant: async () => { game.value.participantRole = 'primary'; game.value.lifecycleControl = true },
    persistCurrentSetup: async () => {
      persists++
      if (delayed) await gate.promise
      context.applyInputSetup({ ...setup, forceApply: true })
      return true
    },
    saveDraft: async () => true,
    enterCollaboration: async () => ({ gmId: 'm', side: 'H', participant: { role: 'primary', control: true },
      draft: { status: 'ok', payload: { status: 'H1_done' }, sharedState: {} },
      inputSetup: { H: differentPeerSetup ? { ...setup, revision: 3, lineup: [setup.lineup[0], { ...setup.lineup[1], playerId: 'peer' }, setup.lineup[2]] } : setup, A: null } }),
    syncState: async () => true, saveLocal: async () => true, payloadFromState: game => ({ status: game.halfStatus }), cloneState: game => ({ ...game }),
    didInputQuery: () => ({}), navigateTo: async () => { navigations++ },
  })
  const functions = ['setupFingerprint', 'currentSetupFingerprint', 'applyInputSetup', 'entrySetupSnapshot', 'lifecycleErrorMessage', 'saveEntrySetup', 'enterPreparedHalf']
    .map(name => source.match(new RegExp(`(?:async )?function ${name}\\([\\s\\S]*?\\n}`))[0]).join('\n')
  vm.runInContext(transformSync(functions, { loader: 'ts', format: 'cjs' }).code, context)
  const declarations = source.slice(source.indexOf('const entrySetupFingerprint ='), source.indexOf('function lifecycleErrorMessage'))
  vm.runInContext(transformSync(declarations, { loader: 'ts', format: 'cjs' }).code, context)
  return { context, game, gate, ready: () => vm.runInContext('setupSaved.value', context), navigations: () => navigations, persists: () => persists }
}

for (const baseline of [false, true]) test(`second-half preparation saves once and enters after ${baseline ? 'baseline' : 'already-applied'} substitution ACK`, async () => {
  const env = halfEntryEnvironment({ baseline })
  const before = env.context.entrySetupSnapshot()
  await env.context.saveEntrySetup()
  assert.equal(env.context.lifecycleError.value, '', `${before}\n${env.context.entrySetupSnapshot()}\nedit ${vm.runInContext('entryEditRevision', env.context)}`)
  assert.equal(env.ready(), true)
  assert.equal(env.game.value.assigned.o7, 'in')
  assert.equal(env.game.value.assigned.b0, 'out')
  await env.context.enterPreparedHalf('H2')
  assert.equal(env.navigations(), 1)
  assert.equal(env.game.value.halfStatus, 'H2')
})

test('a re-entered primary sees the saved setup and enters without saving it again', async () => {
  const env = halfEntryEnvironment()
  env.context.savedEntryFingerprint.value = vm.runInContext('entryFingerprint.value', env.context)
  env.context.restoredSetupSaved.value = true
  assert.equal(env.ready(), true)
  await env.context.enterPreparedHalf('H2')
  assert.equal(env.context.lifecycleError.value, '')
  assert.equal(env.persists(), 0)
  assert.equal(env.navigations(), 1)
  assert.equal(env.game.value.halfStatus, 'H2')
})

test('user changes during slow setup save require confirmation even when changed back', async () => {
  const env = halfEntryEnvironment({ delayed: true })
  const saving = env.context.saveEntrySetup()
  await settle()
  env.game.value.assigned.o7 = 'edited'
  env.game.value.assigned.o7 = 'in'
  env.gate.resolve()
  await saving
  assert.match(env.context.lifecycleError.value, /세팅이 변경/)
  assert.equal(env.ready(), false)
  assert.equal(env.context.preparedInput.value, null)
})

test('a genuinely different peer setup during preparation cannot silently allow half entry', async () => {
  const env = halfEntryEnvironment({ differentPeerSetup: true })
  await env.context.saveEntrySetup()
  assert.match(env.context.lifecycleError.value, /세팅이 변경/)
  assert.equal(env.ready(), false)
  assert.equal(env.navigations(), 0)
})
