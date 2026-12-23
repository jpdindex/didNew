<script setup lang="ts">
import { Timestamp, deleteField, doc, getDoc, updateDoc } from 'firebase/firestore'
import { useInputPreview } from '~/composables/useInputPreview'
import type { HalfStatus, MatchSnapshot, MatchSquadPlayer, MatchState, SubRecord } from '~/composables/useMatchState'
import type { Half } from '~/types/schema'
import type { InputPayload } from '~/composables/useMatchDraft'
import type { DraftRestoreResponse } from '~/composables/useMatchCollaboration'
import { cloneState, payloadFromState } from '~/composables/useMatchDraft'
import { formatMatchClock, formatMatchMinute } from '~/utils/matchClock'
import type { DidRecord } from '~/utils/didLogic'
import { isOwnGoalRecord } from '~/utils/didLogic'
import {
  BENCH_COUNT,
  BENCH_IDS,
  FORMATIONS,
  GK_SLOT,
  assignmentsFromLineup,
  lineupAssignmentOrder as formationAssignmentOrder,
  lineupOrderForSlot,
  orderedOutfieldSlotIds,
} from '~/utils/formationLayout'
import {
  GRASS_LINE_OPTIONS,
  GRASS_PATTERNS,
  type GrassLines,
  type GrassPattern,
  grassBackground,
  grassLabel,
  matchGrassOverride,
  stadiumGrass,
  stadiumGrassCode,
} from '~/utils/grass'

const route = useRoute()
// 경기 스케줄은 이 화면의 이전 기록이다. 버튼과 태블릿 뒤로가기가 같은 기록으로 돌아가게 한다.
const returnTo = useReturnNavigation()
const matchId = computed(() => String(route.query.matchId ?? ''))
const match = computed(() => ({
  date: String(route.query.date ?? '') || '2024-12-15', time: String(route.query.time ?? '12:00'),
  league: String(route.query.league ?? '') || 'LALIGA', round: String(route.query.round ?? '') || '17R',
  stadium: String(route.query.stadium ?? '') || 'Fubol de Vallecas',
  home: String(route.query.home ?? '') || 'Vallecano', away: String(route.query.away ?? '') || 'Real Madrid',
}))
const kpis = ['TAP', 'DAP', 'BAP', 'Shoot', 'DTP', 'Goal', 'SSR', 'ASR']
const isPercentKpi = (key: string) => key === 'SSR' || key === 'ASR'
const kpiHalf = ref<'all' | 'H1' | 'H2'>('all')
type DashboardKpi = Record<(typeof kpis)[number], number>
const emptyDashboardKpi = (): DashboardKpi => ({ TAP: 0, DAP: 0, DTP: 0, Shoot: 0, Goal: 0, OG: 0, SSR: 0, BAP: 0, ASR: 0 })
const dashboardKpis = ref<{ H: Record<'all' | 'H1' | 'H2', DashboardKpi>; A: Record<'all' | 'H1' | 'H2', DashboardKpi> }>({
  H: { all: emptyDashboardKpi(), H1: emptyDashboardKpi(), H2: emptyDashboardKpi() },
  A: { all: emptyDashboardKpi(), H1: emptyDashboardKpi(), H2: emptyDashboardKpi() },
})
const dashboardKpiLoaded = reactive<Record<'all' | 'H1' | 'H2', boolean>>({
  all: false,
  H1: false,
  H2: false,
})
let dashboardKpiTimer: ReturnType<typeof setInterval> | undefined
let lobbyKpiRefreshTimer: ReturnType<typeof setTimeout> | undefined
let lobbyRefreshBusy = false
let lastLobbyVersions = ''
const lobbySetupRevisions = { H: 0, A: 0 }
const dashboardKpiLoading = new Set<'all' | 'H1' | 'H2'>()
let appliedSetupFingerprint = ''
let appliedSetupRevision = -1
let pendingSetupFingerprint = ''
let applyingRemoteSetup = false
let lobbyActive = true
let initialKpisLoading = true
let lobbyHistoryPromise: Promise<unknown> | undefined
let lobbyHistoryLoaded = false
const lobbyTeam = route.query.team === 'away' ? 'away' : 'home'
const lobbyMatchId = matchId.value
const isCurrentLobby = () => lobbyActive && game.value.matchId === lobbyMatchId && game.value.team === lobbyTeam

// ---- 공유 상태 ----
// TeamSelection ↔ DidInput 이 함께 쓰는 임시 스토어(useState). 전반/후반 종료 후
// 이 화면(대기 화면)으로 돌아왔을 때 라인업·스코어·기록이 그대로 남아있어야 하므로,
// selectedTeam/formationKey/assigned/side/inputMode/잔디 설정을 전부 여기로 옮겼다.
const game = useMatchState()
const { request } = useBackendApi()
const liveRoom = useLiveRoom()
const { preview: previewInput, schedule: scheduleInputPreview } = useInputPreview()
const { saveLocal, save: saveDraft, finalizeAdvanced, restoreFinalRaw, recoverFinalRaw, recover: recoverDraft, hydrate } = useMatchDraft()
const { join: joinCollaboration, enter: enterCollaboration, start: startCollaboration, stop: stopCollaboration, syncSetup, syncState, roomStatus, acceptServer, keepLocal } = useMatchCollaboration()
const preparedInput = usePreparedInput()
const savedEntryFingerprint = ref('')
const restoredSetupSaved = ref(false)
let restoredEntryPromise: Promise<void> | undefined
// 서버 세팅과 저장 여부를 확인하기 전에는 이전에 남아 있던 화면을 보여주지 않는다.
const lobbyReady = ref(false)
let bootstrapPrimaryUid: string | null = null
const lobbyAuth = useNuxtApp().$auth
const lifecycleBusy = ref(false)
const lifecycleError = ref('')
const bootstrapApplied = ref(false)

// 전반 시작~종료 구간에는 전반 데이터를, 후반 시작~종료 구간에는 후반 데이터를 자동으로 보여준다.
watch(() => game.value.halfStatus, (st) => {
  if (st === 'H1' || st === 'H1_done') kpiHalf.value = 'H1'
  else if (st === 'H2' || st === 'H2_done') kpiHalf.value = 'H2'
  else if (st === 'final' || st === 'ready') kpiHalf.value = 'all'
}, { immediate: true })
watch(kpiHalf, half => {
  if (!bootstrapApplied.value || initialKpisLoading) return
  void loadDashboardKpis(half).catch(() => false)
})

// schedule 에서 다른 경기를 새로 선택해 들어온 경우(matchId 가 바뀐 경우)에는
// 이전 경기의 라인업·기록이 남아있으면 안 되므로 초기화한다.
if (matchId.value && game.value.matchId !== matchId.value) {
  resetMatchState()
  game.value.matchId = matchId.value
}
// 일정 화면에서 선택한 팀은 새 세션마다 명시적으로 적용한다. 같은 경기의 반대 팀으로
// 다시 들어오는 경우에도 useState에 남아 있던 이전 팀을 재사용하면 안 된다.
game.value.team = route.query.team === 'away' ? 'away' : 'home'
const requestedRole = route.query.role === 'assistant' || route.query.role === 'manager' ? route.query.role : 'primary'
const lobbyParticipantReady = ref(false)
game.value.participantRole = requestedRole
game.value.lifecycleControl = requestedRole === 'primary'

const players = computed<MatchSquadPlayer[]>(() => (game.value.team === 'home' ? game.value.squads.home : game.value.squads.away))

type FieldSide = 'left' | 'right'
type InputSideStatus = {
  rawStatus: string | null
  completed: boolean
  fieldSide: FieldSide | null
  lifecycleStatus?: HalfStatus
}
const inputStatus = ref<{ H: InputSideStatus; A: InputSideStatus }>({
  H: { rawStatus: null, completed: false, fieldSide: null },
  A: { rawStatus: null, completed: false, fieldSide: null },
})

type InputBootstrapSession = {
  status: 'ok' | 'missing'
  gmId: string
  side: 'H' | 'A'
  payload?: InputPayload
  clientState?: MatchState
  summaryOnly?: boolean
  sharedState?: Partial<MatchState>
}

type InputSetup = {
  formationKey: string
  fieldSide: FieldSide | null
  lineup: Array<Record<string, unknown>>
  lineupIsBaseline?: boolean
  subs: SubRecord[]
  inputMode: '분석' | '실시간'
  revision: number
  forceApply?: boolean
}

type InputBootstrap = {
  H: MatchSquadPlayer[]
  A: MatchSquadPlayer[]
  matchSnapshot: MatchSnapshot
  inputStatus: { H: InputSideStatus; A: InputSideStatus }
  inputSetup: { H: InputSetup | null; A: InputSetup | null }
  session: InputBootstrapSession
  score?: { home: number; away: number }
  dashboardKpiHalves?: Array<'all' | 'H1' | 'H2'>
  dashboardKpis: { H: Record<'all' | 'H1' | 'H2', DashboardKpi>; A: Record<'all' | 'H1' | 'H2', DashboardKpi> }
  lobbyState?: Record<'H' | 'A', LobbySideState>
  primaryUid?: string | null
}

type LobbySideState = {
  revision: number
  roomEpoch: number
  setupRevision: number
  closed: boolean
  score?: number | null
  sharedState: Partial<MatchState>
}

const lobbyScore = ref<{ home: number; away: number } | null>(null)

function applyInputSetup(setup: InputSetup | null | undefined) {
  if (!setup || !FORMATIONS[setup.formationKey]) return
  const assigned = assignmentsFromLineup(setup.formationKey, setup.lineup)
  if (!Object.keys(assigned).length) return
  const revision = Number(setup.revision || 0)
  const fingerprint = setupFingerprint(setup)
  // A delayed bootstrap/socket response is allowed to fill an empty
  // lobby, but it must never replace a lineup the analyst has just placed and
  // not yet received an acknowledgement for.
  if (revision < appliedSetupRevision) return
  if (pendingSetupFingerprint && fingerprint !== pendingSetupFingerprint && !setup.forceApply) return
  appliedSetupRevision = Math.max(appliedSetupRevision, revision)
  appliedSetupFingerprint = fingerprint
  if (pendingSetupFingerprint === fingerprint) pendingSetupFingerprint = ''
  applyingRemoteSetup = true
  game.value.formationKey = setup.formationKey
  if (setup.fieldSide === 'left' || setup.fieldSide === 'right') game.value.side = setup.fieldSide
  if (setup.lineupIsBaseline) {
    for (const sub of [...setup.subs].sort((a, b) => HALF_ORDER[a.half]! * 100000 + a.seconds - (HALF_ORDER[b.half]! * 100000 + b.seconds))) {
      const outSlot = Object.entries(assigned).find(([, playerId]) => playerId === sub.outPlayer)?.[0]
      const inSlot = Object.entries(assigned).find(([, playerId]) => playerId === sub.inPlayer)?.[0]
      // A saved pre-half lineup can already contain the substitution. Replay
      // only while OUT is on the field and IN is still on the bench.
      if (outSlot && inSlot && !outSlot.startsWith('b') && inSlot.startsWith('b')) {
        [assigned[outSlot], assigned[inSlot]] = [assigned[inSlot], assigned[outSlot]]
      }
    }
  }
  game.value.assigned = assigned
  game.value.subs = setup.subs.map(sub => ({ ...sub }))
  game.value.inputMode = setup.inputMode
  nextTick(() => { applyingRemoteSetup = false })
}

async function startLobbyCollaboration() {
  if (lobbyJoinPromise) await lobbyJoinPromise
  if (!isCurrentLobby() || joinedLobbyRole === undefined) return false
  const targetMatchId = game.value.matchId
  const targetTeam = game.value.team
  const targetRole = game.value.participantRole
  const targetLifecycleControl = game.value.lifecycleControl
  const isCurrentLobbySession = () => game.value.matchId === targetMatchId && game.value.team === targetTeam

  return startCollaboration(game.value, {
    resetPending: () => {
      pendingSetupFingerprint = ''
      if (formationSaveTimer) clearTimeout(formationSaveTimer)
    },
    applyState: (state) => {
      if (!isCurrentLobbySession()) return
      // Draft shared state contains only lifecycle, score and timer fields.
      // Keep route-selected team/role and the loaded squads local to this lobby.
      Object.assign(game.value, state)
      if (lobbyScore.value) {
        const ownKey = targetTeam === 'away' ? 'away' : 'home'
        const ownScore = targetTeam === 'away' ? state.awayScore : state.homeScore
        if (inputStatus.value[targetTeam === 'away' ? 'A' : 'H'].rawStatus !== 'final' && typeof ownScore === 'number') {
          lobbyScore.value[ownKey] = ownScore
        }
        game.value.homeScore = lobbyScore.value.home
        game.value.awayScore = lobbyScore.value.away
      }
      game.value.matchId = targetMatchId
      game.value.team = targetTeam
      game.value.participantRole = targetRole
      game.value.lifecycleControl = targetLifecycleControl
    },
    applyRecords: (records) => {
      if (!isCurrentLobbySession()) return
      game.value.records = records
      // The lobby has a server KPI view. Refresh it after a peer event instead
      // of waiting for its recovery timer.
      if (lobbyHistoryLoaded) queueLobbyKpiRefresh()
    },
    applyCards: (cards) => {
      if (!isCurrentLobbySession()) return
      game.value.cards = cards
    },
    snapshotReady: () => {
      if (isCurrentLobbySession()) lobbyHistoryLoaded = true
    },
    applySetup: (setup) => {
      if (!isCurrentLobbySession()) return
      applyInputSetup(setup)
      applySetupFieldSides({
        H: targetTeam === 'home' ? setup : null,
        A: targetTeam === 'away' ? setup : null,
      })
    },
  })
}

function ensureLobbyParticipant(role = game.value.participantRole) {
  if (joinedLobbyRole === role) return Promise.resolve()
  if (lobbyJoinPromise) return lobbyJoinPromise
  const join = joinCollaboration(game.value, role)
    .then(async () => {
      joinedLobbyRole = game.value.participantRole
      lobbyParticipantReady.value = true
      // Replace the lobby's recovery reader with a participant connection.
      // Clear the in-flight join before starting so it cannot await itself.
      if (lobbyJoinPromise === join) lobbyJoinPromise = undefined
      lobbyHistoryPromise = undefined
      lobbyHistoryLoaded = false
      await ensureLobbyHistory()
    })
    .finally(() => {
      if (lobbyJoinPromise === join) lobbyJoinPromise = undefined
    })
  lobbyJoinPromise = join
  return join
}

async function loadCorrectionAccess(side: 'H' | 'A') {
  const user = lobbyAuth.currentUser
  const access = await request<NonNullable<DraftRestoreResponse['participant']> & { revision: number; roomEpoch: number }>(
    `/api/v1/match-input/drafts/${encodeURIComponent(lobbyMatchId)}/${side}/correction-access`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: requestedRole, displayName: user?.displayName || user?.email || undefined }),
    },
  )
  if (!isCurrentLobby() || lobbyAuth.currentUser?.uid !== user?.uid) return
  await liveRoom.observe(lobbyMatchId, side, access.revision, access.roomEpoch)
  if (!isCurrentLobby() || lobbyAuth.currentUser?.uid !== user?.uid) return
  game.value.participantRole = access.role
  game.value.recorderLevel = access.level
  game.value.lifecycleControl = access.control
  game.value.participantName = user?.displayName || user?.email || ''
  lobbyParticipantReady.value = true
}

function setupFingerprint(setup: Pick<InputSetup, 'formationKey' | 'fieldSide' | 'lineup' | 'subs' | 'inputMode'>) {
  return JSON.stringify({
    formationKey: setup.formationKey,
    fieldSide: setup.fieldSide,
    inputMode: setup.inputMode,
    lineup: [...setup.lineup].map(item => ({
      playerId: item.playerId, slot: item.slot, order: item.order, type: item.type,
      inHalf: item.inHalf ?? null, inSeconds: item.inSeconds ?? null,
      outHalf: item.outHalf ?? null, outSeconds: item.outSeconds ?? null,
    })).sort((a, b) => String(a.slot).localeCompare(String(b.slot))),
    subs: setup.subs.map(sub => ({ id: sub.id, half: sub.half, seconds: sub.seconds,
      outPlayer: sub.outPlayer, inPlayer: sub.inPlayer,
    })).sort((a, b) => `${a.half}:${a.seconds}:${a.outPlayer}:${a.inPlayer}:${a.id}`.localeCompare(`${b.half}:${b.seconds}:${b.outPlayer}:${b.inPlayer}:${b.id}`)),
  })
}

function currentSetupFingerprint() {
  const squad = game.value.team === 'away' ? game.value.squads.away : game.value.squads.home
  const lineup = Object.entries(game.value.assigned).map(([slot, playerId]) => {
    const player = squad.find(candidate => candidate.playerId === playerId)
    const subOut = game.value.subs.find(sub => sub.outPlayer === playerId)
    const subIn = game.value.subs.find(sub => sub.inPlayer === playerId)
    return {
      playerId, slot, order: lineupOrderForSlot(game.value.formationKey, slot),
      type: slot.startsWith('b') ? 'BENCH' : 'START', no: player?.no, name: player?.name, pos: player?.pos,
      inHalf: subIn?.half ?? (slot.startsWith('b') ? null : 'H1'),
      inSeconds: subIn?.seconds ?? (slot.startsWith('b') ? null : 0),
      outHalf: subOut?.half ?? null, outSeconds: subOut?.seconds ?? null,
    }
  })
  return setupFingerprint({ formationKey: game.value.formationKey, fieldSide: game.value.side, lineup, subs: game.value.subs, inputMode: game.value.inputMode })
}

async function loadBootstrap() {
  if (!matchId.value) return
  const side = game.value.team === 'away' ? 'A' : 'H'
  return await request<InputBootstrap>(
    `/api/v1/match-input/matches/${encodeURIComponent(matchId.value)}/bootstrap?side=${side}&phase=setup`,
  )
}

function applyBootstrap(payload: InputBootstrap) {
  if (payload.lobbyState) lastLobbyVersions = lobbyVersionKey(payload.lobbyState)
  game.value.squads = { home: payload.H, away: payload.A }
  game.value.matchSnapshot = payload.matchSnapshot
  inputStatus.value = payload.inputStatus
  dashboardKpis.value = payload.dashboardKpis
  dashboardKpiLoaded.all = false
  dashboardKpiLoaded.H1 = false
  dashboardKpiLoaded.H2 = false
  for (const half of payload.dashboardKpiHalves ?? []) {
    dashboardKpiLoaded[half] = true
  }

  const selectedTeam = game.value.team
  const selectedStatus = selectedTeam === 'home' ? payload.inputStatus.H : payload.inputStatus.A
  const setups = payload.inputSetup ?? { H: null, A: null }
  applySetupFieldSides(setups)
  const selectedSetup = selectedTeam === 'home' ? setups.H : setups.A
  bootstrapPrimaryUid = payload.primaryUid ?? null
  if (payload.session.summaryOnly) {
    // The compact setup phase never hydrates transient UI/clientState fields.
    if (selectedStatus.lifecycleStatus === 'ready') resetForInputTeam(selectedTeam)
    Object.assign(game.value, payload.session.sharedState || {})
  } else if (payload.session.status === 'ok' && payload.session.payload) {
    hydrate(game.value, payload.session.payload, payload.session.clientState)
  } else if (selectedStatus.lifecycleStatus === 'ready') {
    resetForInputTeam(selectedTeam)
  } else if (selectedStatus.lifecycleStatus === 'final') {
    // Final-match lobby bootstrap deliberately avoids RAW hydration.  The
    // recording head already establishes the only lifecycle fact this screen
    // needs; RAW is loaded later only for an explicit correction action.
    game.value.halfStatus = 'final'
    game.value.clockStartedAt = null
  } else if (selectedStatus.lifecycleStatus && selectedStatus.lifecycleStatus !== 'final') {
    game.value.halfStatus = selectedStatus.lifecycleStatus
  }
  // Drafts are transient collaboration state. The snapshot is the lobby
  // authority for formation, field side and player placement.
  applyInputSetup(selectedSetup)
  if (payload.score) {
    lobbyScore.value = { ...payload.score }
    game.value.homeScore = payload.score.home
    game.value.awayScore = payload.score.away
  }
  return Boolean(selectedSetup) || (payload.session.status === 'ok' && Boolean(payload.session.payload))
}

async function loadSquads() {
  if (!matchId.value) return
  const payload = await request<{
    H: MatchSquadPlayer[]
    A: MatchSquadPlayer[]
    matchSnapshot: MatchSnapshot
    inputStatus: { H: InputSideStatus; A: InputSideStatus }
    inputSetup: { H: InputSetup | null; A: InputSetup | null }
  }>(`/api/v1/match-input/matches/${encodeURIComponent(matchId.value)}/squads`)
  if (!isCurrentLobby()) return
  const squads = { home: payload.H, away: payload.A }
  game.value.squads = squads
  game.value.matchSnapshot = payload.matchSnapshot
  inputStatus.value = payload.inputStatus
  return { squads, snapshot: payload.matchSnapshot, inputSetup: payload.inputSetup }
}

async function loadDashboardKpis(half: 'all' | 'H1' | 'H2' = kpiHalf.value) {
  if (!isCurrentLobby() || !matchId.value || dashboardKpiLoading.has(half)) return
  dashboardKpiLoading.add(half)
  try {
    const payload = await request<{ kpis: { H: DashboardKpi; A: DashboardKpi } }>(
      `/api/v1/match-input/matches/${encodeURIComponent(lobbyMatchId)}/dashboard-kpis?half=${half}`,
    )
    if (!isCurrentLobby()) return
    dashboardKpis.value.H[half] = payload.kpis.H
    dashboardKpis.value.A[half] = payload.kpis.A
    dashboardKpiLoaded[half] = true
    // KPI responses never mutate the already displayed formation or lineup.
  } finally {
    dashboardKpiLoading.delete(half)
  }
}

function queueLobbyKpiRefresh() {
  if (!isCurrentLobby() || initialKpisLoading || lobbyKpiRefreshTimer) return
  // Coalesce peer events and the two-sided version check into one refresh.
  lobbyKpiRefreshTimer = setTimeout(() => {
    lobbyKpiRefreshTimer = undefined
    if (!isCurrentLobby()) return
    if (typeof document !== 'undefined' && document.hidden) { lastLobbyVersions = ''; return }
    if (dashboardKpiLoading.has(kpiHalf.value)) {
      queueLobbyKpiRefresh()
      return
    }
    void loadDashboardKpis(kpiHalf.value).catch(() => { lastLobbyVersions = '' })
  }, 1200)
}

function lobbyVersionKey(sides: Record<'H' | 'A', LobbySideState>) {
  return JSON.stringify((['H', 'A'] as const).map(side => {
    const state = sides[side]
    return [state.revision, state.roomEpoch, state.closed]
  }))
}

async function refreshLobbyState() {
  if (!isCurrentLobby() || initialKpisLoading || lobbyRefreshBusy || (typeof document !== 'undefined' && document.hidden)) return
  lobbyRefreshBusy = true
  try {
    const response = await request<{ sides: Record<'H' | 'A', LobbySideState> }>(
      `/api/v1/match-input/matches/${encodeURIComponent(lobbyMatchId)}/lobby-state`,
    )
    if (!isCurrentLobby()) return
    if (!lobbyScore.value && (typeof response.sides.H.score === 'number' || typeof response.sides.A.score === 'number')) {
      lobbyScore.value = { home: game.value.homeScore, away: game.value.awayScore }
    }
    const selectedSide = lobbyTeam === 'away' ? 'A' : 'H'
    const selected = response.sides[selectedSide]
    if (joinedLobbyRole === undefined && inputStatus.value[selectedSide].rawStatus !== 'final') {
      // Only server-owned clock/score/lifecycle fields are returned here.
      Object.assign(game.value, selected.sharedState)
    }
    for (const side of ['H', 'A'] as const) {
      const state = response.sides[side]
      if (lobbyScore.value && typeof state.score === 'number' && (state.closed || inputStatus.value[side].rawStatus !== 'final')) {
        lobbyScore.value[side === 'H' ? 'home' : 'away'] = state.score
      }
      if (state.closed) {
        inputStatus.value[side] = { ...inputStatus.value[side], rawStatus: 'final', completed: true, lifecycleStatus: 'final' }
      } else if (state.sharedState.halfStatus && inputStatus.value[side].rawStatus !== 'final') {
        inputStatus.value[side].lifecycleStatus = state.sharedState.halfStatus
      }
    }
    if (lobbyScore.value) {
      game.value.homeScore = lobbyScore.value.home
      game.value.awayScore = lobbyScore.value.away
    }
    const needsSetup = (['H', 'A'] as const).some(side => response.sides[side].setupRevision > lobbySetupRevisions[side])
    if (needsSetup) {
      const setupResponse = await request<{ inputSetup: { H: InputSetup | null; A: InputSetup | null } }>(
        `/api/v1/match-input/matches/${encodeURIComponent(lobbyMatchId)}/input-setup`,
      )
      if (!isCurrentLobby()) return
      applySetupFieldSides(setupResponse.inputSetup)
      applyInputSetup(setupResponse.inputSetup[selectedSide])
    }
    const versions = lobbyVersionKey(response.sides)
    if (versions !== lastLobbyVersions || !dashboardKpiLoaded[kpiHalf.value]) {
      lastLobbyVersions = versions
      queueLobbyKpiRefresh()
    }
  } catch {
    // Keep the painted setup. The next lightweight check retries recovery.
  } finally {
    lobbyRefreshBusy = false
  }
}

async function loadInitialKpis() {
  const half = game.value.halfStatus.startsWith('H1') ? 'H1'
    : game.value.halfStatus.startsWith('H2') ? 'H2' : null
  try {
    if (half) {
      const side = lobbyTeam === 'away' ? 'A' : 'H'
      const payload = await request<Pick<InputBootstrap, 'dashboardKpis'>>(
        `/api/v1/match-input/matches/${encodeURIComponent(lobbyMatchId)}/bootstrap?side=${side}&phase=preview&half=${half}`,
      )
      if (!isCurrentLobby()) return
      dashboardKpis.value.H[half] = payload.dashboardKpis.H[half]
      dashboardKpis.value.A[half] = payload.dashboardKpis.A[half]
      dashboardKpiLoaded[half] = true
    }
  } catch {
    // Recovery polling retries the visible preview without delaying setup.
  } finally {
    if (isCurrentLobby()) {
      initialKpisLoading = false
      // Full-match KPI and collaboration history are the third stage.
      void loadDashboardKpis('all').catch(() => false)
      if (kpiHalf.value !== 'all' && kpiHalf.value !== half) void loadDashboardKpis(kpiHalf.value).catch(() => false)
      void ensureLobbyHistory().catch(() => false)
    }
  }
}

async function ensureLobbyHistory() {
  if (!isCurrentLobby() || inputStatus.value[lobbyTeam === 'away' ? 'A' : 'H'].rawStatus === 'final') return Promise.resolve()
  if (joinedLobbyRole === undefined && !lobbyJoinPromise && game.value.halfStatus === 'ready') return
  if (!lobbyHistoryPromise) {
    lobbyHistoryPromise = startLobbyCollaboration().catch(error => {
      lobbyHistoryPromise = undefined
      throw error
    })
  }
  await lobbyHistoryPromise
  if (!lobbyHistoryLoaded && game.value.halfStatus !== 'ready') {
    throw new Error('기록을 불러오는 중입니다. 잠시 후 다시 시도하세요.')
  }
}

function oppositeFieldSide(side: FieldSide): FieldSide {
  return side === 'left' ? 'right' : 'left'
}

function counterpartFieldSide(team: 'home' | 'away'): FieldSide | null {
  const other = team === 'home' ? inputStatus.value.A : inputStatus.value.H
  return other.fieldSide ? oppositeFieldSide(other.fieldSide) : null
}

function applyOpponentFieldSideDefault(team: 'home' | 'away') {
  if (game.value.side !== null) return
  const automatic = counterpartFieldSide(team)
  if (automatic) game.value.side = automatic
}

function applySetupFieldSides(setups: { H: InputSetup | null; A: InputSetup | null }) {
  for (const side of ['H', 'A'] as const) {
    if (setups[side]) lobbySetupRevisions[side] = Math.max(lobbySetupRevisions[side], setups[side]!.revision || 0)
    const fieldSide = setups[side]?.fieldSide
    if (fieldSide === 'left' || fieldSide === 'right') inputStatus.value[side].fieldSide = fieldSide
  }
}

function applyCurrentMatchSquads(squads: { home: MatchSquadPlayer[]; away: MatchSquadPlayer[] }, snapshot: MatchSnapshot) {
  // Draft/RAW 복원에는 당시의 화면 스냅샷도 포함되어 있다. 그 스냅샷으로 현재
  // 계약 기간 기준 명단을 덮으면 새로 합류한 선수(예: 사카)가 목록에서 사라진다.
  // 기록과 배치는 그대로 두되, 선택 목록의 정본만 이번 조회 결과로 유지한다.
  game.value.squads = squads
  game.value.matchSnapshot = snapshot
}

// ---- Player List 정렬 (포지션 / 등번호 / 이름) ----
type SortKey = 'position' | 'number' | 'name'
const sortKey = ref<SortKey>('position')
const POS_ORDER: Record<string, number> = { GK: 0, FW: 1, MF: 2, DF: 3 }
const jerseyOrder = (no: string) => /^\d+$/.test(no.trim()) ? Number(no) : Number.MAX_SAFE_INTEGER

// 선수 그리드: 7열, 행 수는 선수 수에 맞춰(최소 6행) 빈칸 행이 남지 않게 해 카드 세로를 확보한다.
const PLAYER_GRID_COLS = 7
const playerGridRows = computed(() => Math.max(6, Math.ceil(players.value.length / PLAYER_GRID_COLS)))
const playerGridFillers = computed(() => playerGridRows.value * PLAYER_GRID_COLS - players.value.length)

const sortedPlayers = computed(() => {
  const list = players.value.map(p => ({ p, id: p.playerId }))
  if (sortKey.value === 'number') {
    return list.sort((a, b) => Number(a.p.no) - Number(b.p.no))
  }
  if (sortKey.value === 'name') {
    return list.sort((a, b) => a.p.name.localeCompare(b.p.name))
  }
  // 포지션: GK → FW → MF → DF. 같은 포지션에서는 등번호 숫자순, 번호가 없으면 뒤로 보낸다.
  return list.sort((a, b) =>
    (POS_ORDER[a.p.pos ?? ''] ?? 9) - (POS_ORDER[b.p.pos ?? ''] ?? 9)
    || jerseyOrder(a.p.no) - jerseyOrder(b.p.no))
})

// ---- 포메이션 ----
const formations = FORMATIONS
const gkSlot = GK_SLOT
const benchIds = BENCH_IDS

// 화면 전환/편집 중에만 의미있는 순수 UI 상태 — 공유할 필요 없어 로컬로 둔다.
const menuOpen = ref(false)
const activeSlot = ref<string | null>(null)
const matchInfoEditMode = ref(false)
// 시작 전에도 세팅을 저장하고 나면 잠그고, "경기 정보 변경"을 눌러야 다시 바꿀 수 있다.
const matchInfoLockedByStatus = computed(() => game.value.halfStatus !== 'ready' || setupSaved.value)
const canToggleMatchInfoEdit = computed(() =>
  game.value.lifecycleControl && (game.value.halfStatus !== 'ready' || setupSaved.value || matchInfoEditMode.value)
)
const matchInfoEditable = computed(() =>
  !lifecycleBusy.value && game.value.lifecycleControl && (!matchInfoLockedByStatus.value || matchInfoEditMode.value)
)
let formationSaveTimer: ReturnType<typeof setTimeout> | undefined
let lobbyClockTimer: ReturnType<typeof setInterval> | undefined
let pendingSetupSave: Promise<boolean> | undefined
let lobbyJoinPromise: Promise<void> | undefined
let joinedLobbyRole: 'primary' | 'assistant' | 'manager' | undefined

const outfieldSlots = computed(() => (game.value.formationKey ? formations[game.value.formationKey].slots : []))

// 라인업 입력 순서는 화면 좌표 기준이다: 좌상단 → 우측, 그 다음 아래 줄 → ... → GK → 벤치.
// formation 배열의 원래 인덱스(o0...)는 수비부터 시작하므로 그대로 쓰면 좌하단이 첫 슬롯이 된다.
const lineupAssignmentOrder = computed(() => {
  return formationAssignmentOrder(game.value.formationKey)
})

function firstEmptyLineupSlot() {
  return lineupAssignmentOrder.value.find(id => game.value.assigned[id] === undefined) ?? null
}

function pickFormation(key: string) {
  if (!matchInfoEditable.value) return
  const previous = { ...game.value.assigned }
  const previousOutfield = lineupAssignmentOrder.value.filter(slot => slot.startsWith('o')).map(slot => previous[slot]).filter((id): id is string => Boolean(id))
  const previousBench = benchIds.map(slot => previous[slot]).filter((id): id is string => Boolean(id))
  game.value.formationKey = key
  menuOpen.value = false
  // Formation changes reflow people; they never discard an existing lineup.
  Object.keys(game.value.assigned).forEach(k => delete game.value.assigned[k])
  if (previous.gk) game.value.assigned.gk = previous.gk
  const newOutfieldSlots = orderedOutfieldSlotIds(key)
  newOutfieldSlots.forEach((slot, index) => {
    if (previousOutfield[index]) game.value.assigned[slot] = previousOutfield[index]
  })
  const used = new Set(Object.values(game.value.assigned))
  const benchPool = [...previousOutfield.slice(newOutfieldSlots.length), ...previousBench].filter(id => !used.has(id))
  benchIds.forEach((slot, index) => {
    if (benchPool[index]) game.value.assigned[slot] = benchPool[index]
  })
  activeSlot.value = firstEmptyLineupSlot()
}

async function recoverSelectedTeamState() {
  const selectedTeam = game.value.team
  const serverState = selectedTeam === 'home' ? inputStatus.value.H : inputStatus.value.A
  const rawCompleted = serverState.rawStatus === 'final'

  // 종료된 팀은 현장의 IndexedDB/Draft가 남아 있더라도 최종 RAW를 화면 정본으로
  // 사용한다. 수정 버튼만 RAW를 Draft로 복제하는 쓰기 동작을 수행한다.
  if (rawCompleted) return await recoverFinalRaw(game.value)

  const draftRecovered = await recoverDraft(game.value)

  // Online lifecycle state wins over device-local IndexedDB. A missing Draft
  // means a genuinely new ready session, not an old half from this browser.
  if (serverState.lifecycleStatus === 'ready') {
    if (draftRecovered) resetForInputTeam(selectedTeam)
    return false
  }
  if (serverState.lifecycleStatus && serverState.lifecycleStatus !== 'final') {
    game.value.halfStatus = serverState.lifecycleStatus
  }
  return draftRecovered
}

async function loadRecorderProfile() {
  const { $auth, $authReady } = useNuxtApp()
  await $authReady
  const user = $auth.currentUser
  if (!user) return
  const profile = await request<{ name?: string; level?: 'basic' | 'advanced' }>('/api/v1/match-input/recorder-profile')
  if (!isCurrentLobby()) return
  if (profile.level === 'basic' || profile.level === 'advanced') game.value.recorderLevel = profile.level
  game.value.participantName = String(profile.name || user.displayName || user.email || '')
}

// 테스트용: 포메이션/진영/전체 슬롯을 랜덤으로 한 번에 채움
function fillTestData() {
  if (!matchInfoEditable.value) return
  const keys = Object.keys(formations)
  const key = keys[Math.floor(Math.random() * keys.length)]
  game.value.formationKey = key
  menuOpen.value = false
  Object.keys(game.value.assigned).forEach(k => delete game.value.assigned[k])

  const pool = [...players.value]
  for (let i = pool.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1))
      ;[pool[i], pool[j]] = [pool[j], pool[i]]
  }

  const gkPool = pool.filter(player => player.pos === 'GK')
  const outfieldPool = pool.filter(player => player.pos !== 'GK')
  const gk = gkPool[0]
  if (gk) game.value.assigned.gk = gk.playerId
  const outfieldIds = orderedOutfieldSlotIds(key)
  outfieldIds.forEach((id, i) => {
    const player = outfieldPool[i]
    if (player) game.value.assigned[id] = player.playerId
  })
  const alreadyAssigned = new Set(Object.values(game.value.assigned))
  const benchPool = pool.filter(player => !alreadyAssigned.has(player.playerId))
  benchIds.forEach((id, i) => {
    const player = benchPool[i]
    if (player) game.value.assigned[id] = player.playerId
  })

  activeSlot.value = null
  game.value.side = Math.random() < 0.5 ? 'left' : 'right'
}

// 입력 팀은 경기 선택 화면에서 역할 검증을 거쳐 확정한다. 대기실에서는 상대 팀 KPI만
// 참고하고, 팀 카드 클릭으로 다른 팀 입력 세션으로 전환하지 않는다.
const canSwitchInputTeam = computed(() => true)

function resetForInputTeam(team: 'home' | 'away') {
  // match/squad와 화면 공통 설정은 유지하되, 실제 입력 세션은 H/A별로 완전히 분리한다.
  // 점수는 경기 공통 정보라 현재 값을 이어받는다. records/lineup/half 상태는 절대 넘기지 않는다.
  const shared = {
    matchId: game.value.matchId,
    squads: game.value.squads,
    matchSnapshot: game.value.matchSnapshot,
    homeScore: game.value.homeScore,
    awayScore: game.value.awayScore,
    inputMode: game.value.inputMode,
    grassPattern: game.value.grassPattern,
    grassLines: game.value.grassLines,
    mirrored: game.value.mirrored,
    recorderLevel: game.value.recorderLevel,
    participantRole: game.value.participantRole,
    lifecycleControl: game.value.lifecycleControl,
    participantName: game.value.participantName,
  }
  Object.assign(game.value, {
    ...shared,
    team,
    formationKey: '',
    assigned: {},
    side: null,
    halfStatus: 'ready',
    seconds: 0,
    h1Seconds: 0,
    h2Seconds: 0,
    records: [],
    subs: [],
    cards: [],
    clockStartedAt: null,
    formationChanges: [],
    h1Locked: false,
    h2Locked: false,
  })
  // 화면을 비우는 초기화는 사용자의 라인업 편집이 아니다. 편집으로 잡히면 빈 라인업이
  // "저장 대기"로 고정돼, 뒤이어 받은 서버 세팅(저장된 라인업)을 applyInputSetup 이 거절한다.
  applyingRemoteSetup = true
  nextTick(() => { applyingRemoteSetup = false })
}

async function pickTeam(team: 'home' | 'away') {
  if (game.value.team !== team) return
  if (!canSwitchInputTeam.value || game.value.team === team || lifecycleBusy.value) return
  lifecycleBusy.value = true
  lifecycleError.value = ''
  stopCollaboration()
  const squads = game.value.squads
  const snapshot = game.value.matchSnapshot
  const previousTeam = game.value.team
  const previousFieldSide = game.value.side as FieldSide | null
  let selectedSetup: InputSetup | null = null
  try {
    // 서버 lifecycle과 별개로, 현재 팀의 프론트 상태를 IndexedDB에 먼저 보존한다.
    // H/A는 `${gmId}_H`, `${gmId}_A`로 분리되므로 팀을 왕복해도 KPI/라인업/기록이 섞이지 않는다.
    await saveLocal(game.value, game.value.halfStatus === 'final')
    resetForInputTeam(team)
    const recovered = await recoverSelectedTeamState()
    if (snapshot) applyCurrentMatchSquads(squads, snapshot)
    const refreshed = await loadSquads()
    if (refreshed) {
      applyCurrentMatchSquads(refreshed.squads, refreshed.snapshot)
      const setups = refreshed.inputSetup ?? { H: null, A: null }
      applySetupFieldSides(setups)
      selectedSetup = team === 'home' ? setups.H : setups.A
      applyInputSetup(selectedSetup)
    }
    if (!recovered && !selectedSetup) {
      // 처음 입력하는 반대 팀은 완전히 새 세션으로 시작한다.
      // 먼저 입력하던 팀의 진영을 알고 있으면 즉시 반대로 잡고,
      // 새로고침/다른 기기처럼 로컬 상태가 없으면 RAW recording의 fieldSide를 사용한다.
      game.value.halfStatus = 'ready'
      game.value.formationKey = ''
      game.value.assigned = {}
      game.value.side = previousTeam !== team && previousFieldSide
        ? oppositeFieldSide(previousFieldSide)
        : counterpartFieldSide(team)
    }
    matchInfoEditMode.value = false
    subOpen.value = false
    menuOpen.value = false
    activeSlot.value = game.value.halfStatus === 'ready' && game.value.formationKey ? firstEmptyLineupSlot() : null
    void startLobbyCollaboration().catch(() => false)
  } catch (error) {
    lifecycleError.value = error instanceof Error ? error.message : '입력 팀 상태를 전환하지 못했습니다.'
    void startLobbyCollaboration().catch(() => false)
  } finally {
    lifecycleBusy.value = false
  }
}

// 탭-탭으로 자리 교환: 채워진 슬롯을 탭해 선택한 뒤 다른 슬롯을 탭하면 두 선수 자리가
// 바뀐다(목표가 빈 자리면 그냥 그리로 옮긴다). 태블릿 터치 기준 — 드래그 앤 드롭 대신
// 이 방식을 쓴다. 같은 슬롯을 다시 탭하면 선택 취소.
// 선택된 슬롯이 비어 있으면(=일반적인 배정 흐름) 기존처럼 activeSlot 만 바뀐다.
function clickSlot(id: string) {
  if (!matchInfoEditable.value) return
  if (id !== 'gk' && !game.value.formationKey) return
  const prev = activeSlot.value
  if (prev === id) {
    activeSlot.value = null
    return
  }
  if (prev && game.value.assigned[prev] !== undefined) {
    const fromPlayerId = game.value.assigned[prev]!
    const toPlayerId = game.value.assigned[id]
    // GK와 필드/벤치 슬롯을 서로 바꾸면 포지션 계약이 깨진다.
    // 빈 슬롯으로 옮기는 경우도 assignToSlot과 동일한 제약을 적용한다.
    const byId = new Map(players.value.map(player => [player.playerId, player]))
    const fromIsGk = byId.get(fromPlayerId)?.pos === 'GK'
    const toIsGk = toPlayerId === undefined ? fromIsGk : byId.get(toPlayerId)?.pos === 'GK'
    const allows = (slot: string, isGk: boolean) => slot.startsWith('b') || (slot === 'gk' ? isGk : !isGk)
    if (!allows(id, fromIsGk) || (toPlayerId !== undefined && !allows(prev, toIsGk))) {
      activeSlot.value = null
      return
    }
    if (toPlayerId === undefined) delete game.value.assigned[prev]
    else game.value.assigned[prev] = toPlayerId
    game.value.assigned[id] = fromPlayerId
    activeSlot.value = null
    return
  }
  activeSlot.value = id
}

const usedPlayerIds = computed(() => new Set(Object.values(game.value.assigned)))

function advanceAfter(slotId: string) {
  const order = lineupAssignmentOrder.value
  const currentIndex = order.indexOf(slotId)
  if (currentIndex < 0) {
    activeSlot.value = firstEmptyLineupSlot()
    return
  }
  activeSlot.value = order.slice(currentIndex + 1).find(id => game.value.assigned[id] === undefined) ?? null
}

function assignToSlot(slotId: string, playerId: string) {
  if (!matchInfoEditable.value) return
  const player = players.value.find(item => item.playerId === playerId)
  if (!player) return

  // 포지션이 맞지 않는 배정은 DID 입력 단계에서 되돌릴 수 없으므로
  // 여기서 차단한다. GK 슬롯에는 GK만, 필드/벤치에는 GK 외 선수만 둔다.
  const isGk = player.pos === 'GK'
  if (slotId === 'gk' && !isGk) return
  if (slotId.startsWith('o') && isGk) return

  // 이미 다른 슬롯에 배정된 선수는 중복 배정하지 않는다. 현재 슬롯에
  // 같은 선수가 있는 경우에는 그대로 두어 탭 입력이 무해하게 동작한다.
  const current = game.value.assigned[slotId]
  if (current === playerId) {
    advanceAfter(slotId)
    return
  }
  if (usedPlayerIds.value.has(playerId)) return
  game.value.assigned[slotId] = playerId
  advanceAfter(slotId)
}

function pickPlayer(playerId: string) {
  if (!matchInfoEditable.value || !activeSlot.value) return
  assignToSlot(activeSlot.value, playerId)
}

// ---- 드래그 앤 드롭으로 선수 배정 ----
// (Player List 패널에서 슬롯으로 끌어다 놓는 기존 기능. 마우스 기준이라 태블릿에서도
// 되는지는 별개 — 여기서는 손대지 않는다.)
const dragPlayerId = ref<string | null>(null)
function onDragStart(playerId: string) {
  if (!matchInfoEditable.value) return
  dragPlayerId.value = playerId
}

function recordFormationChange() {
  if (applyingRemoteSetup) return
  if (!bootstrapApplied.value || !matchInfoEditable.value) return
  if (!game.value.matchId) return
  // Lock the local lineup immediately, before the debounce starts. A late
  // response from the old server snapshot must not erase a just-picked player.
  pendingSetupFingerprint = currentSetupFingerprint()
  if (formationSaveTimer) clearTimeout(formationSaveTimer)
  formationSaveTimer = undefined
  if (subOpen.value) return // Preview swaps are persisted together by Submit.
  // Before either half, the visible save button owns setup persistence.
  if (game.value.halfStatus === 'ready' || game.value.halfStatus === 'H1_done') {
    formationSaveTimer = undefined
    return
  }
  formationSaveTimer = setTimeout(() => {
    if (!game.value.lifecycleControl || !matchInfoEditable.value) return
    const fingerprint = currentSetupFingerprint()
    if (!game.value.formationKey || fingerprint === appliedSetupFingerprint && !pendingSetupFingerprint) return
    if (pendingSetupFingerprint !== fingerprint) return
    const half = game.value.halfStatus
    if ((half === 'H1' || half === 'H2') && game.value.matchSnapshot) {
      game.value.formationChanges.push({
        half,
        seconds: game.value.seconds,
        formationKey: game.value.formationKey,
        assigned: { ...game.value.assigned },
      })
    }
    // Setup only changes when a formation/lineup action happens. Timer and
    // record autosaves must not rewrite this durable lobby snapshot.
    void persistCurrentSetup(fingerprint)
  }, 300)
}

function persistCurrentSetup(fingerprint = currentSetupFingerprint()): Promise<boolean> {
  if (!game.value.lifecycleControl) return Promise.resolve(false)
  if (!game.value.formationKey) return Promise.resolve(false)
  if (pendingSetupFingerprint === fingerprint && pendingSetupSave) return pendingSetupSave
  pendingSetupFingerprint = fingerprint
  const save = syncSetup(game.value)
    .then(saved => {
      if (saved && pendingSetupFingerprint === fingerprint) {
        appliedSetupFingerprint = fingerprint
        pendingSetupFingerprint = ''
      }
      return saved
    })
    .catch(() => {
      // Keep the visible local lineup intact; the next explicit lineup action
      // retries it instead of allowing an old remote snapshot to wipe it.
      if (pendingSetupFingerprint === fingerprint) appliedSetupFingerprint = ''
      return false
    })
  pendingSetupSave = save
  void save.finally(() => {
    if (pendingSetupSave === save) pendingSetupSave = undefined
  })
  return save
}

watch([() => game.value.formationKey, () => game.value.assigned, () => game.value.side], recordFormationChange, { deep: true })
function onDrop(slotId: string) {
  if (!matchInfoEditable.value || dragPlayerId.value === null) return
  if (slotId !== 'gk' && !slotId.startsWith('b') && !game.value.formationKey) return
  assignToSlot(slotId, dragPlayerId.value)
  dragPlayerId.value = null
}

const benchFilledCount = computed(() => benchIds.filter(id => game.value.assigned[id] !== undefined).length)
function scrollBenchHorizontally(e: WheelEvent) {
  const bench = e.currentTarget as HTMLElement
  bench.scrollLeft += Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY
}
const benchDragging = ref(false)
let benchDragPointerId: number | null = null
let benchDragStartX = 0
let benchDragStartScrollLeft = 0
let benchDragMoved = false
let suppressBenchClickUntil = 0

function startBenchDrag(e: PointerEvent) {
  // 터치는 브라우저의 기본 좌우 스와이프를 그대로 사용하고, 마우스만 직접 처리한다.
  if (e.pointerType !== 'mouse' || e.button !== 0) return
  const bench = e.currentTarget as HTMLElement
  benchDragPointerId = e.pointerId
  benchDragStartX = e.clientX
  benchDragStartScrollLeft = bench.scrollLeft
  benchDragMoved = false
}

function moveBenchDrag(e: PointerEvent) {
  if (benchDragPointerId !== e.pointerId) return
  const dx = e.clientX - benchDragStartX
  if (!benchDragMoved && Math.abs(dx) < 4) return
  const bench = e.currentTarget as HTMLElement
  // 누르자마자 capture 하면 click/dblclick 이 슬롯 버튼이 아니라 .bench 로 가버린다.
  // 실제로 끌기 시작했을 때만 capture 해서 슬롯 클릭·더블클릭(빼기)이 살아 있게 한다.
  if (!benchDragMoved) bench.setPointerCapture(e.pointerId)
  benchDragMoved = true
  benchDragging.value = true
  bench.scrollLeft = benchDragStartScrollLeft - dx
  e.preventDefault()
}

function endBenchDrag(e: PointerEvent) {
  if (benchDragPointerId !== e.pointerId) return
  const bench = e.currentTarget as HTMLElement
  if (benchDragMoved) suppressBenchClickUntil = Date.now() + 300
  benchDragging.value = false
  benchDragPointerId = null
  if (bench.hasPointerCapture(e.pointerId)) bench.releasePointerCapture(e.pointerId)
}

function suppressBenchClickAfterDrag(e: MouseEvent) {
  if (Date.now() >= suppressBenchClickUntil) return
  e.preventDefault()
  e.stopPropagation()
}
const starterCount = computed(() => outfieldSlots.value.filter((_, index) => game.value.assigned[`o${index}`]).length + (game.value.assigned.gk ? 1 : 0))
// 후보는 선택 사항이다. 포메이션의 필드 10명과 GK만 확정되면 시작할 수 있다.
const canStart = computed(() => !!game.value.formationKey && !!game.value.side && starterCount.value === outfieldSlots.value.length + 1 && !(game.value.halfStatus === 'H1_done' && subSaveError.value))

function entrySetupSnapshot() {
  // Compare visible input choices, not server lineup metadata or JSON key
  // order. Baseline and already-replayed lineups may represent the same view.
  return JSON.stringify({ formationKey: game.value.formationKey, fieldSide: game.value.side,
    inputMode: game.value.inputMode, assigned: Object.entries(game.value.assigned).sort(([a], [b]) => a.localeCompare(b)),
    subs: game.value.subs.map(sub => ({ id: sub.id, half: sub.half, seconds: sub.seconds,
      outPlayer: sub.outPlayer, inPlayer: sub.inPlayer,
    })).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b))),
    grass: game.value.grassPattern, lines: game.value.grassLines,
  })
}
const entrySetupFingerprint = computed(entrySetupSnapshot)
let entryEditRevision = 0
watch(entrySetupFingerprint, () => {
  if (!applyingRemoteSetup) entryEditRevision += 1
}, { flush: 'sync' })
const entryFingerprint = computed(() => JSON.stringify({
  matchId: game.value.matchId, team: game.value.team, status: game.value.halfStatus,
  setup: entrySetupFingerprint.value,
}))
// 저장된 세팅을 먼저 복원하고 입장 데이터는 화면 뒤에서 준비한다.
const setupSaved = computed(() => savedEntryFingerprint.value === entryFingerprint.value && game.value.lifecycleControl &&
  (preparedInput.value ? preparedInput.value.participant.role === game.value.participantRole : restoredSetupSaved.value))
watch(entryFingerprint, () => {
  savedEntryFingerprint.value = ''
  restoredSetupSaved.value = false
  preparedInput.value = null
}, { flush: 'sync' })

function lifecycleErrorMessage(error: unknown, fallback: string) {
  const message = error instanceof Error ? error.message : ''
  return message.includes('primary_already_assigned')
    ? '다른 분석관이 먼저 세팅을 저장해 주 분석관으로 확정되었습니다. 일정 화면에서 부 분석관으로 참여하세요.'
    : message || fallback
}

// persist=false: 이미 서버에 저장된 세팅(재입장 복원)이라 다시 쓰지 않고 입장 데이터만 받는다.
async function saveEntrySetup({ persist = true } = {}) {
  if (lifecycleBusy.value || !bootstrapApplied.value || !canStart.value || matchInfoEditMode.value) return
  if (game.value.halfStatus !== 'ready' && game.value.halfStatus !== 'H1_done') return
  lifecycleBusy.value = true
  lifecycleError.value = ''
  savedEntryFingerprint.value = ''
  preparedInput.value = null
  const editRevision = entryEditRevision
  const fingerprint = entryFingerprint.value
  try {
    // Viewing the lobby never claims a seat. This explicit save confirms it.
    const inputChunk = preloadRouteComponents('/DidInput').catch(() => undefined)
    await ensureLobbyParticipant(requestedRole)
    await ensureLobbyHistory()
    if (!game.value.lifecycleControl) throw new Error('주 분석관만 세팅을 저장할 수 있습니다.')
    if (formationSaveTimer) {
      clearTimeout(formationSaveTimer)
      formationSaveTimer = undefined
    }
    if (entryEditRevision !== editRevision || entryFingerprint.value !== fingerprint) throw new Error('세팅이 변경되었습니다. 다시 저장하세요.')
    if (persist) {
      if (!await persistCurrentSetup()) throw new Error('포메이션과 명단을 저장하지 못했습니다. 다시 시도하세요.')
      if (entryEditRevision !== editRevision || entryFingerprint.value !== fingerprint) throw new Error('세팅이 변경되었습니다. 다시 저장하세요.')
      // Save the waiting status: preparation must not start the match clock.
      if (!await saveDraft(game.value)) throw new Error('세팅을 서버에 저장하지 못했습니다. 다시 시도하세요.')
    }
    const entry = await enterCollaboration(game.value, requestedRole)
    if (entryEditRevision !== editRevision || entryFingerprint.value !== fingerprint) throw new Error('세팅이 변경되었습니다. 다시 저장하세요.')
    if (!game.value.lifecycleControl) throw new Error('주 분석관의 입장 권한을 확인하지 못했습니다.')
    if (entry.draft.status !== 'ok') throw new Error('저장된 세팅을 확인하지 못했습니다. 다시 시도하세요.')
    if (entry.gmId !== game.value.matchId || entry.side !== (game.value.team === 'away' ? 'A' : 'H')) throw new Error('입력할 경기나 팀이 변경되었습니다. 다시 확인하세요.')
    const selectedSetup = (game.value.team === 'away' ? entry.inputSetup.A : entry.inputSetup.H) || entry.draft.inputSetup
    if (selectedSetup) applyInputSetup(selectedSetup)
    // Fetch the input page chunk while the user is preparing, before navigation.
    await inputChunk
    if (entryEditRevision !== editRevision || entryFingerprint.value !== fingerprint) throw new Error('세팅이 변경되었습니다. 다시 저장하세요.')
    preparedInput.value = entry
    savedEntryFingerprint.value = fingerprint
  } catch (error) {
    lifecycleError.value = lifecycleErrorMessage(error, '세팅 저장에 실패했습니다.')
  } finally {
    lifecycleBusy.value = false
  }
}

// 재입장 복원 전용: 이미 주 분석관으로 확정된 경기에서 입장 데이터만 받는다.
// /enter 가 참가 확인과 Draft·라인업 읽기를 한 번에 하므로 /participants·poll 은 생략한다.
async function prepareRestoredEntry() {
  const fingerprint = entryFingerprint.value
  const editRevision = entryEditRevision
  const isCurrent = () => isCurrentLobby() && entryEditRevision === editRevision && entryFingerprint.value === fingerprint
  try {
    void preloadRouteComponents('/DidInput').catch(() => undefined)
    const entry = await enterCollaboration(game.value, requestedRole, isCurrent)
    if (!isCurrent() || !game.value.lifecycleControl || entry.draft.status !== 'ok') return
    if (entry.gmId !== game.value.matchId || entry.side !== (game.value.team === 'away' ? 'A' : 'H')) return
    const selectedSetup = (game.value.team === 'away' ? entry.inputSetup.A : entry.inputSetup.H) || entry.draft.inputSetup
    if (selectedSetup) applyInputSetup(selectedSetup)
    preparedInput.value = entry
    savedEntryFingerprint.value = entryFingerprint.value
    if (game.value.halfStatus === 'H1_done') {
      joinedLobbyRole = game.value.participantRole
      lobbyParticipantReady.value = true
      if (!initialKpisLoading) {
        lobbyHistoryPromise = undefined
        void ensureLobbyHistory().catch(() => false)
      }
    }
  } catch {
    // 입장 버튼의 기존 경로(saveEntrySetup persist:false)가 다시 시도한다.
  }
}

function removeFromSlot(slotId: string) {
  if (!matchInfoEditable.value || game.value.assigned[slotId] === undefined) return
  delete game.value.assigned[slotId]
  activeSlot.value = slotId
}

// DidInput 으로 넘어갈 때 공통으로 실어보내는 쿼리.
// date/league/round/stadium/time 은 TeamSelection 표시에만 쓰지만, DidInput 은 이 값을
// 그대로 들고 있다가 전반/후반 종료 시 TeamSelection 으로 돌아올 때 되돌려준다.
// editReturnStatus: 수정 화면에서 "대기방으로 나가기"를 눌렀을 때 되돌아갈 halfStatus.
// 이미 끝난 half 를 고치러 온 거면 'H1_done'/'H2_done' 으로, 정지 중이던 half 를
// 고치러 온 거면 'H1'/'H2' 로 넘긴다 — 그래야 나갈 때 원래 있던 화면으로 정확히 복귀한다.
function didInputQuery(resumeHalf?: '전반' | '후반', edit?: boolean, editReturnStatus?: HalfStatus, finalCorrection = false) {
  return {
    matchId: matchId.value,
    date: match.value.date,
    time: match.value.time,
    league: match.value.league,
    round: match.value.round,
    stadium: match.value.stadium,
    home: match.value.home,
    away: match.value.away,
    side: game.value.side,
    mode: game.value.inputMode,
    team: game.value.team,
    grass: game.value.grassPattern,
    lines: game.value.grassLines,
    role: game.value.participantRole,
    ...(resumeHalf ? { resumeHalf } : {}),
    ...(edit ? { edit: '1' } : {}),
    ...(editReturnStatus ? { editReturn: editReturnStatus } : {}),
    ...(finalCorrection ? { finalCorrection: '1' } : {}),
  }
}

// 전반/후반 시작 확인 팝업 — DidInput 의 확인 팝업과 같은 모양(태블릿 터치 기준).
const confirmDialog = ref<{ title: string; message: string; okLabel: string; resolve: (ok: boolean) => void } | null>(null)
function askConfirm(title: string, message = '', okLabel = '확인') {
  confirmDialog.value?.resolve(false)
  return new Promise<boolean>(resolve => { confirmDialog.value = { title, message, okLabel, resolve } })
}
function closeConfirm(ok: boolean) {
  const dialog = confirmDialog.value
  confirmDialog.value = null
  dialog?.resolve(ok)
}

async function enterPreparedHalf(target: 'H1' | 'H2') {
  if (lifecycleBusy.value || !setupSaved.value || !canStart.value || matchInfoEditMode.value) return
  if (restoredEntryPromise) {
    await restoredEntryPromise
    if (lifecycleBusy.value || !isCurrentLobby() || !setupSaved.value || !canStart.value || matchInfoEditMode.value) return
  }
  if (!preparedInput.value) await saveEntrySetup({ persist: false })
  const entry = preparedInput.value
  if (!entry || entry.draft.status !== 'ok') return
  const previousStatus = game.value.halfStatus
  if (previousStatus !== (target === 'H1' ? 'ready' : 'H1_done')) return
  const previousSeconds = game.value.seconds
  const previousClockStartedAt = game.value.clockStartedAt
  lifecycleBusy.value = true
  lifecycleError.value = ''
  try {
    if (!game.value.lifecycleControl) throw new Error('주 분석관만 입장할 수 있습니다.')
    game.value.halfStatus = target
    game.value.seconds = 0
    game.value.clockStartedAt = Date.now()
    // Reuse prepared entry immediately. The durable outbox confirms the start
    // in the background; DidInput displays its pending/error status.
    void syncState(game.value).catch(() => false)
    void saveLocal(game.value).catch(() => false)
    preparedInput.value = {
      ...entry,
      draft: {
        ...entry.draft,
        payload: payloadFromState(game.value),
        clientState: cloneState(game.value),
        sharedState: {
          ...entry.draft.sharedState,
          halfStatus: target, seconds: 0, clockStartedAt: game.value.clockStartedAt,
        },
      },
    }
    await navigateTo({ path: '/DidInput', query: didInputQuery(target === 'H2' ? '후반' : undefined) })
  } catch (error) {
    game.value.halfStatus = previousStatus
    game.value.seconds = previousSeconds
    game.value.clockStartedAt = previousClockStartedAt
    lifecycleError.value = lifecycleErrorMessage(error, '입장에 실패했습니다.')
  } finally {
    lifecycleBusy.value = false
  }
}

async function startFirstHalf() {
  if (!setupSaved.value) return saveEntrySetup()
  if (lifecycleBusy.value || !canStart.value || matchInfoEditMode.value) return
  if (!await askConfirm('전반전을 시작하시겠습니까?', '시작하면 경기 시간이 흐르기 시작합니다.', '전반전 시작')) return
  return enterPreparedHalf('H1')
}
function roleLabel(role: 'primary' | 'assistant' | 'manager') {
  return role === 'primary' ? '주 분석관' : role === 'manager' ? '매니저' : '부 분석관'
}

async function enterAsAssistant() {
  lifecycleBusy.value = true
  lifecycleError.value = ''
  try {
    game.value.participantRole = requestedRole === 'manager' ? 'manager' : 'assistant'
    await ensureLobbyParticipant(game.value.participantRole)
    // The shared Draft subscription in DidInput replaces this local shell with
    // the primary analyst's current clock, lineup, and records.
    navigateTo({ path: '/DidInput', query: didInputQuery() })
  } catch (error) {
    lifecycleError.value = error instanceof Error ? error.message : '주 분석관이 먼저 입력을 시작해야 합니다.'
  } finally {
    lifecycleBusy.value = false
  }
}

// "대기방으로 나가기"로 빠져나온 상태(halfStatus 가 H1/H2 인데 이 화면에 있는 경우)에서
// 나갔던 시간 그대로 다시 들어간다. game.seconds 를 건드리지 않는 것이 핵심이다.
const isPaused = computed(() => game.value.halfStatus === 'H1' || game.value.halfStatus === 'H2')
const pausedHalf = computed<'전반' | '후반'>(() => (game.value.halfStatus === 'H2' ? '후반' : '전반'))
const pausedClock = computed(() => formatMatchClock(game.value.seconds, game.value.halfStatus === 'H2' ? 'H2' : 'H1'))
function reenterHalf() {
  navigateTo({ path: '/DidInput', query: didInputQuery(pausedHalf.value) })
}
// 진행 중 대기방에서는 경기 정보가 기본 잠금 상태다.
// 이 버튼을 눌렀을 때만 라인업/포메이션/진영을 바꿀 수 있고, 변경 완료 시 Draft를 다시 저장한다.
// 변경 취소 시 되돌릴 진입 시점의 라인업/포메이션/진영.
let matchInfoEditBackup: { formationKey: MatchState['formationKey'], assigned: MatchState['assigned'], side: MatchState['side'], subs: MatchState['subs'], formationChangeCount: number } | null = null
async function toggleMatchInfoEdit() {
  lifecycleError.value = ''
  if (!matchInfoEditMode.value) {
    const side = game.value.team === 'away' ? 'A' : 'H'
    if (inputStatus.value[side].rawStatus === 'final' && joinedLobbyRole === undefined) {
      lifecycleBusy.value = true
      try {
        await ensureLobbyParticipant(game.value.participantRole)
        if (!isCurrentLobby() || !game.value.lifecycleControl) return
      } catch (error) {
        lifecycleError.value = lifecycleErrorMessage(error, '경기 정보 변경 권한을 확인하지 못했습니다.')
        return
      } finally {
        lifecycleBusy.value = false
      }
    }
    matchInfoEditBackup = {
      formationKey: game.value.formationKey,
      assigned: { ...game.value.assigned },
      side: game.value.side,
      subs: game.value.subs.map(sub => ({ ...sub })),
      formationChangeCount: game.value.formationChanges.length,
    }
    matchInfoEditMode.value = true
    subOpen.value = false
    menuOpen.value = false
    activeSlot.value = firstEmptyLineupSlot()
    return
  }

  // 시작 전 변경은 세팅 저장을 다시 거쳐야 전반전에 입장할 수 있다.
  if (game.value.halfStatus === 'ready') {
    matchInfoEditMode.value = false
    activeSlot.value = null
    menuOpen.value = false
    if (!setupSaved.value) await saveEntrySetup()
    return
  }

  lifecycleBusy.value = true
  try {
    if (!await syncSetup(game.value)) throw new Error('경기 정보 변경 내용을 저장하지 못했습니다.')
    matchInfoEditMode.value = false
    activeSlot.value = null
    menuOpen.value = false
  } catch (error) {
    lifecycleError.value = error instanceof Error ? error.message : '경기 정보 변경 저장에 실패했습니다.'
  } finally {
    lifecycleBusy.value = false
  }
}

// 변경 취소: 진입 시점 값으로 되돌린다. 진행 중에는 변경이 자동 저장됐을 수 있으므로
// 되돌린 값이 달라졌으면 같은 경로(변경 완료)로 다시 저장한다.
async function cancelMatchInfoEdit() {
  if (!matchInfoEditMode.value || lifecycleBusy.value) return
  const backup = matchInfoEditBackup
  matchInfoEditBackup = null
  if (formationSaveTimer) clearTimeout(formationSaveTimer)
  formationSaveTimer = undefined
  if (!backup) {
    lifecycleError.value = ''
    matchInfoEditMode.value = false
    activeSlot.value = null
    menuOpen.value = false
    return
  }
  const changed = backup.formationKey !== game.value.formationKey || backup.side !== game.value.side ||
    JSON.stringify(backup.subs) !== JSON.stringify(game.value.subs) ||
    backup.formationChangeCount !== game.value.formationChanges.length ||
    JSON.stringify(Object.entries(backup.assigned).sort(([a], [b]) => a.localeCompare(b))) !==
    JSON.stringify(Object.entries(game.value.assigned).sort(([a], [b]) => a.localeCompare(b)))
  game.value.formationKey = backup.formationKey
  game.value.assigned = backup.assigned
  game.value.side = backup.side
  game.value.subs = backup.subs
  game.value.formationChanges.splice(backup.formationChangeCount)
  if (!changed) {
    lifecycleError.value = ''
    matchInfoEditMode.value = false
    activeSlot.value = null
    menuOpen.value = false
    return
  }
  await toggleMatchInfoEdit()
}

// 전반 종료 후 대기 화면(이 화면)에서 고르는 두 가지 선택.
// "수정" = 방금 끝난 전반 기록을 다시 보면서 고치러 DidInput 으로 돌아간다 (PPT 슬라이드 42).
// "후반전 시작" = 스코어/기록을 이어서 후반을 시작한다.
// editReturn 에 "끝난 상태"(H1_done/H2_done)를 넘겨서, 수정 후 "대기방으로 나가기"를
// 누르면 다시 그 끝난 상태(= 후반전 시작 화면)로 돌아오게 한다. halfStatus 를 여기서
// 미리 H1/H2 로 바꾸는 건 DidInput 진입 화면(정지 상태 표시)을 위한 것일 뿐이다.
// target: 후반 종료 뒤에는 전반/후반 수정 버튼이 따로 있어 들어갈 half 를 고른다.
// 전반 종료 상태에서는 전반만 있으므로 target 없이 전반으로 들어간다.
// 수정 화면으로 들어가는 중인 half. 진입(최종 RAW 복원·입력 화면 로딩)이 오래 걸려
// 누른 버튼에 "불러오는 중" 표시를 띄우고 다른 수정 버튼은 막는다.
const enteringEditHalf = ref<'전반' | '후반' | null>(null)
async function navigateToEdit(query: ReturnType<typeof didInputQuery>) {
  try {
    await navigateTo({ path: '/DidInput', query })
  } finally {
    if (isCurrentLobby()) enteringEditHalf.value = null
  }
}

async function editHalf(target?: '전반' | '후반') {
  if (enteringEditHalf.value) return
  const prevStatus = game.value.halfStatus // 'H1_done' | 'H2_done'
  const half = target ?? (prevStatus === 'H2_done' ? '후반' : '전반')
  // 갱신으로 잠긴 half 는 관리자가 풀어주기 전까지 수정할 수 없다.
  if (half === '전반' && game.value.h1Locked) return
  if (half === '후반' && game.value.h2Locked) return
  enteringEditHalf.value = half
  game.value.halfStatus = half === '후반' ? 'H2' : 'H1'
  await navigateToEdit(didInputQuery(half, true, prevStatus))
}
async function startSecondHalf() {
  if (!setupSaved.value) return saveEntrySetup()
  if (lifecycleBusy.value || !canStart.value || matchInfoEditMode.value) return
  if (!await askConfirm('후반전을 시작하시겠습니까?', '시작하면 경기 시간이 흐르기 시작합니다.', '후반전 시작')) return
  return enterPreparedHalf('H2')
}

onMounted(async () => {
  let recovered = false
  try {
    const payload = await loadBootstrap()
    if (!isCurrentLobby()) return
    if (!payload) throw new Error('입력 대기 데이터를 불러오지 못했습니다.')
    recovered = applyBootstrap(payload)
  } catch (error) {
    if (!isCurrentLobby()) return
    try {
      const result = await loadSquads()
      if (!isCurrentLobby()) return
      if (!result) throw error
      applyCurrentMatchSquads(result.squads, result.snapshot)
      const setups = result.inputSetup ?? { H: null, A: null }
      applySetupFieldSides(setups)
      applyInputSetup(game.value.team === 'home' ? setups.H : setups.A)
      const state = inputStatus.value[game.value.team === 'home' ? 'H' : 'A']
      if (state.lifecycleStatus) game.value.halfStatus = state.lifecycleStatus
    } catch (fallbackError) {
      if (isCurrentLobby()) lifecycleError.value = fallbackError instanceof Error ? fallbackError.message : '선수 명단을 불러오지 못했습니다.'
      lobbyReady.value = true
      return
    }
  }
  bootstrapApplied.value = true
  const selectedSide = game.value.team === 'home' ? 'H' : 'A'
  const selectedState = inputStatus.value[selectedSide]
  // A final lobby gets the recorder level in its correction-access response.
  if (selectedState.rawStatus !== 'final') void loadRecorderProfile().catch(() => false)
  // 이미 세팅 저장으로 주 분석관이 된 경기라면, 다시 저장하지 않고 저장된 화면으로 연다.
  // 첫 화면을 그리기 전에 판단해 저장 전 화면이 잠깐 보이지 않게 한다.
  const canRestoreSaved = () => requestedRole === 'primary' && (game.value.halfStatus === 'ready' || game.value.halfStatus === 'H1_done') &&
    canStart.value && !!bootstrapPrimaryUid && bootstrapPrimaryUid === lobbyAuth.currentUser?.uid
  if (canRestoreSaved()) {
    activeSlot.value = null
    savedEntryFingerprint.value = entryFingerprint.value
    restoredSetupSaved.value = true
    restoredEntryPromise = prepareRestoredEntry().finally(() => { restoredEntryPromise = undefined })
  }
  lobbyReady.value = true
  await nextTick()
  if (!isCurrentLobby()) return
  void loadInitialKpis()

  // 완료 경기에서도 서버가 현재 역할·수정 권한을 확인한 뒤에만 버튼을 연다.
  // 시작 전 로비 방문은 등록하지 않는다. 주 분석관은 "세팅 저장"에서 확정된다.
  const lobby = (selectedState.lifecycleStatus ?? 'ready') === 'ready' && game.value.halfStatus === 'ready'
  if (!lobby) {
    // Participation writes must not hold back the player list, formation or KPI paint.
    const check = selectedState.rawStatus === 'final'
      ? loadCorrectionAccess(selectedSide)
      : restoredEntryPromise
        ? restoredEntryPromise.then(() => isCurrentLobby() ? ensureLobbyParticipant(requestedRole) : undefined)
        : ensureLobbyParticipant(requestedRole)
    void check.catch(error => {
      if (!isCurrentLobby()) return
      lifecycleError.value = error instanceof Error
        ? error.message
        : `${roleLabel(requestedRole)} 참여 상태를 확인하지 못했습니다.`
    })
  }
  // Lobby and input screen subscribe to the same per-team Draft channel.
  // Formation, field side and substitutions therefore do not wait for the
  // dashboard polling interval to appear after the other analyst changes them.
  // Collaboration history starts after the visible half preview.
  // 현재 팀에 저장된 세션이 없는 신규 입력이라면, 이미 RAW가 있는 상대 팀의
  // 진영을 기준으로 자동 반대 진영을 지정한다. 저장된 세션의 값은 절대 덮지 않는다.
  if (!recovered && game.value.halfStatus === 'ready') applyOpponentFieldSideDefault(game.value.team)
  if (game.value.halfStatus === 'ready' && game.value.formationKey && !activeSlot.value && !setupSaved.value) {
    activeSlot.value = firstEmptyLineupSlot()
  }
  void loadStadiumGrass()
  void loadTeamCrests()
  lobbyClockTimer = setInterval(() => {
    if ((game.value.halfStatus === 'H1' || game.value.halfStatus === 'H2') && game.value.clockStartedAt) {
      game.value.seconds = Math.max(game.value.seconds, Math.floor((Date.now() - game.value.clockStartedAt) / 1000))
    }
  }, 250)
  // Check only two compact head versions after the initial paint. Fetch KPI
  // or setup only after a change; never scan full Drafts just for viewing.
  if (selectedState.rawStatus !== 'final' || inputStatus.value[lobbyTeam === 'away' ? 'H' : 'A'].rawStatus !== 'final') {
    dashboardKpiTimer = setInterval(() => {
      void refreshLobbyState()
    }, 5000)
  }
})

onUnmounted(() => {
  lobbyActive = false
  if (formationSaveTimer) clearTimeout(formationSaveTimer)
  if (lobbyClockTimer) clearInterval(lobbyClockTimer)
  if (dashboardKpiTimer) clearInterval(dashboardKpiTimer)
  if (lobbyKpiRefreshTimer) clearTimeout(lobbyKpiRefreshTimer)
  stopCollaboration()
})

async function finishMatch() {
  if (roomStatus.value?.finalizationPending && !roomStatus.value.finalizationRetryRequired) return
  const isBasicPrimary = game.value.participantRole === 'primary' && game.value.recorderLevel === 'basic'
  const confirmed = isBasicPrimary
    ? await askConfirm('기록을 제출하시겠습니까?', '관리자 승인 전까지 RAW로 반영되지 않습니다.', '제출')
    : await askConfirm('최종 갱신하시겠습니까?', '기록이 최종 RAW에 반영됩니다.', '최종 갱신')
  if (!confirmed || lifecycleBusy.value) return
  lifecycleBusy.value = true
  lifecycleError.value = ''
  try {
    await ensureLobbyHistory()
    game.value.halfStatus = 'final'
    game.value.clockStartedAt = null
    if (!game.value.lifecycleControl) throw new Error('주 분석관만 제출 또는 최종 갱신을 할 수 있습니다.')
    // BASIC 주 분석관은 최종 Draft를 제출만 한다. RAW 승격은 관리자 승인 화면에서만 가능하다.
    if (game.value.recorderLevel === 'advanced') await finalizeAdvanced(game.value)
    else if (!await saveDraft(game.value)) throw new Error('최종 Draft를 검증 API에 전달하지 못했습니다.')
  } catch (error) {
    if (roomStatus.value?.finalizationPending && !roomStatus.value.finalizationRetryRequired) {
      // The durable request is still retrying in the background.
      game.value.halfStatus = 'final'
      return
    }
    game.value.halfStatus = 'H2_done'
    lifecycleError.value = error instanceof Error ? error.message : '최종 데이터 처리에 실패했습니다.'
    return
  } finally {
    lifecycleBusy.value = false
  }
}

async function editFinal(half: '전반' | '후반' = '후반') {
  if (lifecycleBusy.value || enteringEditHalf.value || !lobbyParticipantReady.value) return
  const side = game.value.team === 'away' ? 'A' : 'H'
  // A final RAW must always enter through confirmed restoration. In
  // particular, a still-unconfirmed manager must never take the assistant
  // shortcut and turn an empty lobby shell into an editable Draft.
  if (inputStatus.value[side].rawStatus === 'final'
    && (!game.value.lifecycleControl || game.value.recorderLevel !== 'advanced')) {
    lifecycleError.value = '최종 기록을 수정할 권한이 없습니다. 관리자 참여 상태를 확인하세요.'
    return
  }
  // 부 분석관은 최종 RAW를 직접 교체하지 않는다. 마지막 half의 Draft 편집으로
  // 들어가면 입력 화면에서 전반/후반을 모두 선택해 수정할 수 있다.
  enteringEditHalf.value = half
  if (!game.value.lifecycleControl || game.value.recorderLevel === 'basic') {
    game.value.halfStatus = 'H2_done'
    await navigateToEdit(didInputQuery(half, true, 'H2_done'))
    return
  }
  lifecycleBusy.value = true
  lifecycleError.value = ''
  let navigating = false
  try {
    void preloadRouteComponents('/DidInput').catch(() => undefined)
    const restored = await restoreFinalRaw(game.value)
    if (!isCurrentLobby()) return
    if (restored?.participant?.control) {
      const { participant } = restored
      game.value.participantRole = participant.role
      game.value.recorderLevel = participant.level
      preparedInput.value = {
        status: 'ok', gmId: restored.gmId, side: restored.side, finalCorrection: true,
        participant: { ...participant, participants: {} }, draft: restored,
        squads: { H: game.value.squads.home, A: game.value.squads.away },
        inputSetup: { H: side === 'H' ? restored.inputSetup : null, A: side === 'A' ? restored.inputSetup : null },
      }
    }
    navigating = true
    lifecycleBusy.value = false
    await navigateToEdit(didInputQuery(half, true, 'H2_done', true))
  } catch (error) {
    if (!navigating) lifecycleError.value = error instanceof Error ? error.message : '최종 RAW를 수정용 Draft로 복원하지 못했습니다.'
  } finally {
    lifecycleBusy.value = false
    if (!navigating && isCurrentLobby()) enteringEditHalf.value = null
  }
}

// basic 등급 전용: 전반/후반 갱신. 누르면 확인 후 그 half 의 수정 버튼과 함께 잠긴다.
// 관리자 잠금 해제 전까지는 다시 누를 수 없다 — 갱신된 데이터를 함부로 고치지 못하게 하려는 것.
function refreshH1() {
  if (game.value.h1Locked) return
  if (!confirm('갱신하면 DB 데이터가 저장됩니다.\n정말 진행하시겠습니까?')) return
  // TODO: 여기서 파이썬 KPI 서비스(jpd-did) 호출 — 판정 + KPI + 5분 구간 1~10.
  // 백엔드 연동 전까지는 잠금 상태만 반영한다.
  game.value.h1Locked = true
}
function refreshH2() {
  if (game.value.h2Locked) return
  if (!confirm('갱신하면 DB 데이터가 저장됩니다.\n정말 진행하시겠습니까?')) return
  // TODO: 여기서 파이썬 KPI 서비스(jpd-did) 호출 — 판정 + KPI + 5분 구간 1~20.
  game.value.h2Locked = true
}
// 잠금 해제는 이 화면(기록자용)에 두지 않는다. 여기 두면 basic 사용자 본인이
// 스스로 풀 수 있게 되어 "관리자만 해제" 라는 전제가 무의미해진다.
// 해제는 /manage(데이터 관리, 관리자 전용 화면)에서만 한다.

// ---- 대기 화면 상태 표시 ----
const statusLabel = computed(() => ({
  ready: '준비중',
  H1: '전반 진행중',
  H1_done: '전반 종료',
  H2: '후반 진행중',
  H2_done: '후반 종료',
  H3: '연장 전반 진행중',
  H3_done: '연장 전반 종료',
  H4: '연장 후반 진행중',
  H4_done: '연장 후반 종료',
  final: '경기 종료',
}[game.value.halfStatus]))

// KPI 는 저장하지 않고 기록(game.records)으로부터 항상 다시 계산한다.
// 현재는 한 번에 한 팀(game.team)의 기록만 입력하므로, 그 팀 쪽 칸에만 값을 채운다.
const kpiRecords = computed(() => {
  if (kpiHalf.value === 'all') return game.value.records
  return game.value.records.filter(r => (r.half ?? 'H1') === kpiHalf.value)
})
const currentPreview = computed(() => previewInput(
  kpiRecords.value,
  kpiHalf.value === 'all' ? undefined : kpiHalf.value,
  `${matchId.value}:${game.value.team === 'home' ? 'H' : 'A'}`,
))
watch([kpiRecords, kpiHalf, () => game.value.team, matchId], () => {
  scheduleInputPreview(
    kpiRecords.value,
    kpiHalf.value === 'all' ? undefined : kpiHalf.value,
    `${matchId.value}:${game.value.team === 'home' ? 'H' : 'A'}`,
  )
}, { deep: true, immediate: true })
const displayedKpis = computed(() => {
  if (kpiHalf.value !== 'all') {
    return {
      H: dashboardKpiLoaded[kpiHalf.value] ? dashboardKpis.value.H[kpiHalf.value] : emptyDashboardKpi(),
      A: dashboardKpiLoaded[kpiHalf.value] ? dashboardKpis.value.A[kpiHalf.value] : emptyDashboardKpi(),
    }
  }
  return {
    H: dashboardKpiLoaded.all ? dashboardKpis.value.H.all : emptyDashboardKpi(),
    A: dashboardKpiLoaded.all ? dashboardKpis.value.A.all : emptyDashboardKpi(),
  }
})

// ---- 입력 오류 감지 ----
// E-Time: 같은 half 안에서 같은 초(seconds)에 두 번 이상 입력된 레코드.
// E-Player: DAP 로 판정됐는데(=DidInput 표에서 선수 선택 버튼이 뜨는데) 선수를 아직 안 고른 레코드.
function fmtErrTime(sec: number, half: Parameters<typeof formatMatchClock>[1]) {
  // 후반은 45분부터 이어서(H2 46:00) 보여준다. 경기 시간 표시와 같은 기준.
  return formatMatchClock(sec, half)
}
const kpiErrors = computed(() => {
  // DidInput 표의 No. 열과 같은 기준(그 half 레코드만 추린 순서)으로 번호를 매겨,
  // 오류 목록에 찍힌 No.가 수정 화면에서 보이는 행 번호와 그대로 일치하게 한다.
  const numberByHalf: Record<'H1' | 'H2', Map<string, number>> = { H1: new Map(), H2: new Map() }
  for (const halfKey of ['H1', 'H2'] as const) {
    game.value.records
      .filter(r => (r.half ?? 'H1') === halfKey)
      .forEach((r, i) => numberByHalf[halfKey].set(r.id, i + 1))
  }

  const halves = kpiHalf.value === 'all' ? (['H1', 'H2'] as const) : [kpiHalf.value]
  const timeList = halves.flatMap(halfKey => {
    const timeGroups = new Map<number, string[]>()
    const records = game.value.records.filter(record => (record.half ?? 'H1') === halfKey)
    for (const record of records) {
      const ids = timeGroups.get(record.seconds) ?? []
      ids.push(record.id)
      timeGroups.set(record.seconds, ids)
    }
    return [...timeGroups.entries()]
      .filter(([, ids]) => ids.length > 1)
      .map(([seconds, ids]) => ({
        half: halfKey,
        time: fmtErrTime(seconds, halfKey),
        nos: ids.map(id => numberByHalf[halfKey].get(id) ?? 0).sort((a, b) => a - b),
      }))
  })
  const playerList = halves.flatMap(halfKey => {
    const records = game.value.records.filter(record => (record.half ?? 'H1') === halfKey)
    const flags = currentPreview.value.flags
    return records
      .filter(record => flags.get(record.id)?.isDap && !record.playerId)
      .map(record => ({ half: halfKey, no: numberByHalf[halfKey].get(record.id) ?? 0, time: fmtErrTime(record.seconds, halfKey) }))
  })
  timeList.sort((a, b) => (a.half === b.half ? 0 : a.half === 'H1' ? -1 : 1) || a.time.localeCompare(b.time))
  playerList.sort((a, b) => (a.half === b.half ? 0 : a.half === 'H1' ? -1 : 1) || a.no - b.no)

  return { eTime: timeList.length, ePlayer: playerList.length, timeList, playerList }
})
// KPI 표의 DTP/Shoot/Goal 행을 누르면 DTP 루트·슈팅(S/H/R)·골(결과 GOAL) 기록 시간을 펼쳐 보여준다.
// 종료 경기는 초기 로비에서 RAW를 생략하므로, 목록을 펼칠 때 읽기 전용으로 불러온다.
const KPI_DETAIL_KEYS = ['DTP', 'Shoot', 'Goal'] as const
type KpiDetailKey = (typeof KPI_DETAIL_KEYS)[number]
const kpiDetailOpen = ref<KpiDetailKey | null>(null)
const finalKpiDetailRecords = ref<DidRecord[] | null>(null)
const kpiDetailLoading = ref(false)
const kpiDetailError = ref('')
const kpiDetailRecords = computed(() => {
  const side = game.value.team === 'away' ? 'A' : 'H'
  return inputStatus.value[side].rawStatus === 'final'
    ? finalKpiDetailRecords.value ?? []
    : game.value.records
})
const kpiDetailPreview = computed(() => previewInput(
  kpiDetailRecords.value,
  kpiHalf.value === 'all' ? undefined : kpiHalf.value,
  `${matchId.value}:${game.value.team === 'home' ? 'H' : 'A'}:detail`,
))
watch([kpiDetailOpen, kpiDetailRecords, kpiHalf], () => {
  if (!kpiDetailOpen.value) return
  void loadFinalKpiDetailRecords()
  scheduleInputPreview(
    kpiDetailRecords.value,
    kpiHalf.value === 'all' ? undefined : kpiHalf.value,
    `${matchId.value}:${game.value.team === 'home' ? 'H' : 'A'}:detail`,
  )
}, { deep: true })
async function loadFinalKpiDetailRecords() {
  const side = game.value.team === 'away' ? 'A' : 'H'
  if (inputStatus.value[side].rawStatus !== 'final' || finalKpiDetailRecords.value !== null || kpiDetailLoading.value) return
  kpiDetailLoading.value = true
  kpiDetailError.value = ''
  try {
    const { payload } = await request<{ payload: InputPayload }>(
      `/api/v1/match-input/matches/${encodeURIComponent(lobbyMatchId)}/recordings/${side}/input-state`,
    )
    if (!isCurrentLobby()) return
    if (payload.gmId !== lobbyMatchId || payload.side !== side || !Array.isArray(payload.records)) {
      throw new Error('경기 기록을 확인하지 못했습니다. 목록을 다시 열어주세요.')
    }
    finalKpiDetailRecords.value = payload.records.map(record => ({
      id: String(record.id), half: record.half as DidRecord['half'],
      seconds: Number(record.halfSeconds), seq: Number(record.seq), area: Number(record.area),
      act: record.act as DidRecord['act'], res: record.res as DidRecord['res'],
      isShot: record.isShot as boolean | undefined, playerId: record.playerId as string | undefined,
      shootPosX: record.shootPosX as number | undefined, shootPosY: record.shootPosY as number | undefined,
      shootDspRange: record.shootDspRange as boolean | undefined,
    }))
  } catch (error) {
    if (isCurrentLobby()) kpiDetailError.value = error instanceof Error ? error.message : '기록 시간을 불러오지 못했습니다. 목록을 다시 열어주세요.'
  } finally {
    kpiDetailLoading.value = false
  }
}
const kpiDetailTimes = computed(() => {
  const kind = kpiDetailOpen.value
  if (!kind) return []
  if (kind === 'DTP') {
    // DTP 는 루트 단위라, 루트가 DTP 로 확정되는 마지막 기록(슈팅)의 시간을 보여준다.
    const byId = new Map(kpiDetailRecords.value.map(record => [record.id, record]))
    return kpiDetailPreview.value.paths
      .filter(path => path.type === 'DTP')
      .map(path => byId.get(path.recordIds[path.recordIds.length - 1] ?? ''))
      .filter((record): record is NonNullable<typeof record> => !!record)
      .sort((a, b) => ((a.half ?? 'H1') === (b.half ?? 'H1') ? a.seconds - b.seconds : (a.half ?? 'H1') === 'H1' ? -1 : 1))
      .map(record => ({ half: record.half ?? 'H1', time: fmtErrTime(record.seconds, record.half ?? 'H1'), dtp: true, og: false }))
  }
  // Shoot 목록에서는 DTP 루트에 속한 슈팅을 다른 색으로 구분한다(어느 슈팅이 DTP 인지 보이게).
  const dtpIds = new Set(kpiDetailPreview.value.paths.filter(path => path.type === 'DTP').flatMap(path => path.recordIds))
  const halves = kpiHalf.value === 'all' ? (['H1', 'H2'] as const) : [kpiHalf.value]
  return halves.flatMap(halfKey => kpiDetailRecords.value
    .filter(record => (record.half ?? 'H1') === halfKey && (kind === 'Goal'
      ? record.res === 'GOAL'
      // 자책골(OWN)은 Shoot 숫자에 세지 않으므로 슈팅 목록에서도 뺀다.
      : (record.act === 'S' || record.act === 'H' || record.act === 'R') && !isOwnGoalRecord(record)))
    .sort((a, b) => a.seconds - b.seconds)
    .map(record => ({
      half: halfKey,
      time: fmtErrTime(record.seconds, halfKey),
      dtp: kind === 'Shoot' && dtpIds.has(record.id),
      // Goal 목록에서는 자책골을 빨간색으로 구분한다.
      og: kind === 'Goal' && isOwnGoalRecord(record),
    })))
})
function isKpiDetailKey(key: string): key is KpiDetailKey {
  return (KPI_DETAIL_KEYS as readonly string[]).includes(key)
}
function toggleKpiDetail(key: string) {
  if (!isKpiDetailKey(key)) return
  kpiDetailOpen.value = kpiDetailOpen.value === key ? null : key
}
// 사이드바에서 E-Time/E-Player 행을 누르면 오류난 시간대/No.를 펼쳐 보여준다.
const errorDetailOpen = ref<'time' | 'player' | null>(null)
function toggleErrorDetail(kind: 'time' | 'player') {
  errorDetailOpen.value = errorDetailOpen.value === kind ? null : kind
}

// ---- 잔디선택 ----
// 레거시 APK 이미지 7종(p000/p1xx/p2xx)과 동일한 조합. 상세는 app/utils/grass.ts.
// 여기서 고른 값을 DidInput 으로 넘겨 경기장 배경에 그대로 적용한다.
const grassOpen = ref(false)
const grassError = ref('')
// 이 경기에서 따로 바꾼 잔디(matches.grassSurface)가 있으면 그걸, 없으면 구장 기본값을 쓴다.
const grassOverridden = ref(false)
const grassSaving = ref(false)
// 대기방 엠블럼: matches의 홈/원정 팀 ID로 teams.crestUrl을 읽는다. 읽는 동안(undefined)은 빈칸,
// 없거나 못 불러오면(null) 팀 이름 첫 글자.
const teamCrests = reactive<{ home: string | null | undefined; away: string | null | undefined }>({ home: undefined, away: undefined })
async function loadTeamCrests() {
  const gmId = lobbyMatchId
  if (!gmId) {
    teamCrests.home = null
    teamCrests.away = null
    return
  }
  try {
    const { $db } = useNuxtApp()
    const match = (await getDoc(doc($db, 'matches', gmId))).data()
    const crestOf = async (teamId: unknown) => typeof teamId === 'string' && teamId
      ? ((await getDoc(doc($db, 'teams', teamId))).data()?.crestUrl as string | undefined) || null
      : null
    const [home, away] = await Promise.all([crestOf(match?.homeTeamId), crestOf(match?.awayTeamId)])
    if (!isCurrentLobby()) return
    teamCrests.home = home
    teamCrests.away = away
  } catch {
    // 엠블럼은 표시용이라 실패해도 글자 표시로 둔다
    if (!isCurrentLobby()) return
    teamCrests.home ??= null
    teamCrests.away ??= null
  }
}
async function loadStadiumGrass() {
  const gmId = lobbyMatchId
  if (!gmId) return
  try {
    const { $db } = useNuxtApp()
    const match = (await getDoc(doc($db, 'matches', gmId))).data()
    if (!isCurrentLobby()) return
    const override = matchGrassOverride(match)
    grassOverridden.value = !!override
    const stadiumId = override ? '' : game.value.matchSnapshot?.stadiumId || match?.stadiumId
    const setting = override ?? (stadiumId ? stadiumGrass((await getDoc(doc($db, 'stadiums', stadiumId))).data()?.surface) : null)
    if (!isCurrentLobby() || grassSaving.value) return
    if (setting) {
      game.value.grassPattern = setting.pattern
      game.value.grassLines = setting.lines
    }
  } catch { grassError.value = '잔디 설정을 불러오지 못했습니다.' }
}
// 이 경기 한정으로 저장한다. 구장 기본값(stadiums.surface)은 건드리지 않는다.
async function setMatchGrass(pattern: GrassPattern, lines: GrassLines) {
  const gmId = lobbyMatchId
  if (!gmId || grassSaving.value) return
  const previous = { pattern: game.value.grassPattern, lines: game.value.grassLines, overridden: grassOverridden.value }
  game.value.grassPattern = pattern
  game.value.grassLines = lines
  grassSaving.value = true
  grassError.value = ''
  try {
    const { $db } = useNuxtApp()
    await updateDoc(doc($db, 'matches', gmId), {
      grassSurface: stadiumGrassCode(pattern, lines),
      grassSurfaceBy: lobbyAuth.currentUser?.uid ?? '',
      grassSurfaceAt: Timestamp.now(),
    })
    grassOverridden.value = true
  } catch {
    if (isCurrentLobby()) {
      game.value.grassPattern = previous.pattern
      game.value.grassLines = previous.lines
      grassOverridden.value = previous.overridden
      grassError.value = '잔디를 저장하지 못했습니다.'
    }
  } finally { grassSaving.value = false }
}
async function resetMatchGrass() {
  const gmId = lobbyMatchId
  if (!gmId || grassSaving.value) return
  grassSaving.value = true
  grassError.value = ''
  try {
    const { $db } = useNuxtApp()
    await updateDoc(doc($db, 'matches', gmId), {
      grassSurface: deleteField(), grassSurfaceBy: deleteField(), grassSurfaceAt: deleteField(),
    })
    grassOverridden.value = false
  } catch { grassError.value = '구장 기본값으로 되돌리지 못했습니다.' }
  finally { grassSaving.value = false }
  if (!grassOverridden.value) await loadStadiumGrass()
}
const grassPanelRef = ref<HTMLElement | null>(null)
const playerPanelRef = ref<HTMLElement | null>(null)
const grassBg = computed(() => grassBackground(game.value.grassPattern, game.value.grassLines))
function openGrass() {
  grassOpen.value = !grassOpen.value
  // 다른 분석관이 바꿨을 수 있으니 열 때마다 최신 값을 다시 읽는다.
  if (grassOpen.value) void loadStadiumGrass()
}
// 잔디 팝업/선수교체 패널 바깥을 누르면 각각 닫는다. 선수교체 토글 버튼도 toolPanel
// 안에 있어서, 그 버튼을 눌러 직접 여닫을 때는 아래 취소 로직이 끼어들지 않는다.
function handleOutsideClick(e: PointerEvent) {
  const target = e.target as Node
  if (grassOpen.value && grassPanelRef.value && !grassPanelRef.value.contains(target)) grassOpen.value = false
  if (subOpen.value && playerPanelRef.value && !playerPanelRef.value.contains(target) && !grassPanelRef.value?.contains(target)) {
    cancelSub()
  }
}
onMounted(() => document.addEventListener('pointerdown', handleOutsideClick))
onUnmounted(() => document.removeEventListener('pointerdown', handleOutsideClick))

// ---- 선수교체 ----
// PPT 슬라이드 37: 좌측 = 교체 아웃 선수, 우측 = 교체 투입 선수, 선택 → 목록추가 → Submit.
// Player List 자리에서 화면을 전환한다.
const subOpen = ref(false)
const subSaving = ref(false)
const subSaveError = ref('')
const cardForPlayer = (playerId: string) => game.value.cards.filter(c => c.player === playerId)
const subOut = ref<string | null>(null) // 빠질 선수의 슬롯 id (선발)
const subIn = ref<string | null>(null) //  들어올 선수의 슬롯 id (후보)
const subTimeMinute = ref(0)
const subTimeSecond = ref(0)
const subTimeTotal = computed(() => subTimeMinute.value * 60 + subTimeSecond.value)
function bumpSubMinute(delta: number) { subTimeMinute.value = Math.max(0, subTimeMinute.value + delta) }
function bumpSubSecond(delta: number) {
  const elapsed = Math.max(0, subTimeTotal.value + delta)
  subTimeMinute.value = Math.floor(elapsed / 60)
  subTimeSecond.value = elapsed % 60
}

const byNo = (a: { p: { no: string } | null }, b: { p: { no: string } | null }) => Number(a.p?.no ?? 0) - Number(b.p?.no ?? 0)
const starterSlots = computed(() =>
  [...outfieldSlots.value.map((_, i) => `o${i}`), 'gk']
    .filter(id => game.value.assigned[id] !== undefined)
    .map(id => ({ id, p: playerAt(id) }))
    .sort(byNo)
)
const benchSlots = computed(() =>
  benchIds
    .filter(id => game.value.assigned[id] !== undefined)
    .map(id => ({ id, p: playerAt(id) }))
    .sort(byNo)
)

// 목록추가한 교체는 바로 반영해서 왼쪽 포메이션에 보이게 한다.
// 취소를 누르면 열었을 때 상태로 되돌리기 위해 스냅샷을 떠둔다.
let subSnapshot: Record<string, string> | null = null
// 저장된 교체 목록에서 "취소"한 것도 Submit 전까지는 확정이 아니므로, Close 시 되돌릴 원본을 둔다.
let subsSnapshot: SubRecord[] | null = null
const subDragId = ref<string | null>(null)
/**
 * 저장 전, 지금 화면에서 진행 중인 교체를 일어난 순서 그대로 쌓아둔다. 스냅샷과의
 * 차이만 비교하면 같은 자리를 두 번 이상 재교체했을 때 중간 기록이 사라지므로,
 * swapSlots 에서 교체가 일어날 때마다 바로 한 건씩 추가한다.
 */
const pendingSubs = ref<SubRecord[]>([])

const isBenchSlot = (id: string) => id.startsWith('b')

/** 한 번 빠진 선수는 다시 못 들어온다(축구 규칙) — 확정된 교체와 목록추가한 교체 모두 기준. DidInput.vue 와 동일 표시. */
const subbedOutPlayers = computed(() => new Set([...game.value.subs, ...pendingSubs.value].map(s => s.outPlayer)))
function isSubbedOut(slotId: string) {
  const playerId = game.value.assigned[slotId]
  return playerId !== undefined && subbedOutPlayers.value.has(playerId)
}
/** 후보에서 교체로 들어온 선수 — 표시만 하고 다시 교체(OUT)될 수 있으므로 막지 않는다. */
const subbedInPlayers = computed(() => new Set([...game.value.subs, ...pendingSubs.value].map(s => s.inPlayer)))
function isSubbedIn(slotId: string) {
  const playerId = game.value.assigned[slotId]
  return playerId !== undefined && subbedInPlayers.value.has(playerId)
}

// 목록추가한 교체는 목록 맨 아래에 붙으므로, 추가될 때마다 끝까지 내려 방금 넣은 항목이 보이게 한다.
const subHistBody = ref<HTMLElement | null>(null)
watch(() => pendingSubs.value.length, (next, prev) => {
  if (next <= prev) return
  nextTick(() => subHistBody.value?.scrollTo({ top: subHistBody.value.scrollHeight, behavior: 'smooth' }))
})

function openSub() {
  if (!matchInfoEditable.value) return
  if (subOpen.value) { cancelSub(); return }
  // 다른 팝업/슬롯 선택 상태를 닫고 교체 패널을 최상위 입력 상태로 연다.
  grassOpen.value = false
  menuOpen.value = false
  activeSlot.value = null
  subSnapshot = { ...game.value.assigned }
  subsSnapshot = [...game.value.subs]
  subOpen.value = true
  subOut.value = null
  subIn.value = null
  pendingSubs.value = []
  const moment = subMoment()
  subTimeMinute.value = moment ? Math.floor(moment.seconds / 60) : 0
  subTimeSecond.value = moment ? moment.seconds % 60 : 0
}
function closeSub() {
  subOpen.value = false
  subSnapshot = null
  subsSnapshot = null
  subOut.value = null
  subIn.value = null
  subDragId.value = null
  pendingSubs.value = []
}
/**
 * 선발 ↔ 후보 자리를 맞바꾼다. 즉시 반영되므로 포메이션에 바로 보인다.
 * 교체 한 건을 그 즉시 pendingSubs 에 쌓는다 — 같은 자리를 다시 교체(재교체)해도
 * 이전 기록이 사라지지 않고 목록에 별도 항목으로 남는다.
 */
function swapSlots(a: string, b: string) {
  if (subSaving.value) return
  const starterSlot = isBenchSlot(a) ? b : a
  const benchSlot = isBenchSlot(a) ? a : b
  const outPlayer = game.value.assigned[starterSlot]!
  const inPlayer = game.value.assigned[benchSlot]!
  const tmp = game.value.assigned[a]!
  game.value.assigned[a] = game.value.assigned[b]!
  game.value.assigned[b] = tmp
  subOut.value = null
  subIn.value = null
  const moment = subMoment()
  if (moment) pendingSubs.value = [...pendingSubs.value, {
    id: crypto.randomUUID(),
    half: moment.half,
    seconds: subTimeTotal.value,
    outPlayer,
    inPlayer,
  }]
}
// 고르기만 하고, 실제 교체는 "목록추가"/"Submit" 에서 한다. 같은 선수를 다시 누르면 선택 해제.
function pickOut(id: string) {
  if (subSaving.value) return
  subOut.value = subOut.value === id ? null : id
}
function pickIn(id: string) {
  if (subSaving.value) return
  subIn.value = subIn.value === id ? null : id
}
const canAddSub = computed(() => subOut.value !== null && subIn.value !== null)
/** 목록추가: 고른 OUT/IN 을 맞바꾸고 미리보기 목록에 올린 뒤, 패널은 열어 둔 채 다음 교체를 받는다. */
function addSub() {
  if (!subOut.value || !subIn.value || subSaving.value || subSaveError.value) return
  swapSlots(subOut.value, subIn.value)
  if (game.value.halfStatus === 'H1_done') {
    game.value.subs = [...game.value.subs, ...pendingSubs.value].sort(
      (a, b) => HALF_ORDER[a.half]! * 100000 + a.seconds - (HALF_ORDER[b.half]! * 100000 + b.seconds)
    )
    pendingSubs.value = []
    void saveImmediateSub()
  }
}

async function saveImmediateSub() {
  if (subSaving.value) return
  subSaving.value = true
  lifecycleBusy.value = true
  subSaveError.value = ''
  try {
    if (!await syncSetup(game.value, 'substitutions')) throw new Error('교체 저장에 실패했습니다. 다시 저장해주세요.')
  } catch (error) {
    subSaveError.value = error instanceof Error ? error.message : '교체 저장에 실패했습니다. 다시 저장해주세요.'
  } finally {
    subSaving.value = false
    lifecycleBusy.value = false
  }
}
function onSubDragStart(id: string) {
  subDragId.value = id
}
function onSubDrop(targetId: string) {
  const src = subDragId.value
  subDragId.value = null
  if (!src || src === targetId) return
  // 선발끼리, 후보끼리는 교체가 아니므로 무시한다
  if (isBenchSlot(src) === isBenchSlot(targetId)) return
  if (isSubbedOut(src) || isSubbedOut(targetId)) return
  // 드래그도 탭과 같이 짝만 골라 두고, 교체 확정은 목록추가/Submit 으로 한다.
  subOut.value = isBenchSlot(src) ? targetId : src
  subIn.value = isBenchSlot(src) ? src : targetId
}
/**
 * 이 화면에서 교체를 "언제" 한 것으로 볼지.
 * 대기 화면이라 시계가 안 도니까 halfStatus 로 시점을 정한다.
 *  - ready        : 아직 경기 전 → 보통 후반 막판에 나올 교체이므로 후반 45:00을 기본값으로 미리 채운다.
 *  - final        : 경기가 끝났으니 교체가 아니다. 기록 안 남김(null)
 *  - H1/H2/H3/H4  : 그 half 를 정지시켜 두고 나온 상태 → 정지된 그 시각
 *  - H1_done      : 하프타임 교체 → 후반 시작 직후인 H2 00:01
 *  - H2_done      : 연장 전반 시작(0초)
 */
function subMoment(): { half: Half; seconds: number } | null {
  const st = game.value.halfStatus
  if (st === 'ready') return { half: 'H2', seconds: 45 * 60 }
  if (st === 'final') return null
  if (st === 'H1_done') return { half: 'H2', seconds: 1 }
  if (st === 'H2_done') return { half: 'H3', seconds: 0 }
  if (st === 'H3_done') return { half: 'H4', seconds: 0 }
  if (st === 'H4_done') return null
  return { half: st, seconds: game.value.seconds }
}

/** Submit: 지금 고른 교체가 있으면 목록에 넣고, 미리보기로 떠 있던 교체를 실제 기록(game.subs)으로 확정하고 닫는다. */
async function saveSub() {
  if (subSaving.value || lifecycleBusy.value || !matchInfoEditable.value) return
  addSub()
  subSaving.value = true
  lifecycleBusy.value = true
  subSaveError.value = ''
  try {
    // Keep IDs stable across a failed save/retry; pending history is a preview
    // until Submit, while lineup + history share the durable setup command.
    game.value.subs = [...new Map([...game.value.subs, ...pendingSubs.value].map(sub => [sub.id, sub])).values()].sort(
      (a, b) => HALF_ORDER[a.half]! * 100000 + a.seconds - (HALF_ORDER[b.half]! * 100000 + b.seconds)
    )
    pendingSubs.value = []
    if (formationSaveTimer) clearTimeout(formationSaveTimer)
    formationSaveTimer = undefined
    if (!await persistCurrentSetup()) throw new Error('교체와 라인업을 저장하지 못했습니다. 다시 Submit 해주세요.')
    closeSub()
  } catch (error) {
    subSaveError.value = error instanceof Error ? error.message : '교체 저장에 실패했습니다.'
  } finally {
    subSaving.value = false
    lifecycleBusy.value = false
  }
}
/** 아직 저장 전인 교체 미리보기 한 건을 되돌린다 — 배치만 원래대로, game.subs 는 손대지 않는다. */
function cancelPendingSub(index: number) {
  const sub = pendingSubs.value[index]
  if (!sub) return
  const entries = Object.entries(game.value.assigned)
  const inSlot = entries.find(([, idx]) => idx === sub.inPlayer)?.[0]
  const outSlot = entries.find(([, idx]) => idx === sub.outPlayer)?.[0]
  if (inSlot && outSlot) {
    game.value.assigned = { ...game.value.assigned, [inSlot]: sub.outPlayer, [outSlot]: sub.inPlayer }
  }
  pendingSubs.value = pendingSubs.value.filter((_, i) => i !== index)
}
/** Close: 저장하지 않고, 열었을 때 상태(배치·교체 목록)로 되돌린 뒤 닫는다. */
function cancelSub() {
  if (subSaving.value) return
  if (game.value.halfStatus === 'H1_done') { closeSub(); return }
  if (subSnapshot) {
    Object.keys(game.value.assigned).forEach(k => delete game.value.assigned[k])
    Object.assign(game.value.assigned, subSnapshot)
  }
  if (subsSnapshot) game.value.subs = subsSnapshot
  closeSub()
}
function playerAt(id: string) {
  const playerId = game.value.assigned[id]
  return playerId === undefined ? null : players.value.find(player => player.playerId === playerId) ?? null
}

// ---- 교체 이력 표시 — DidInput.vue 의 교체 패널과 같은 형식으로 보여준다 ----
const HALF_ORDER: Record<string, number> = { H1: 1, H2: 2, H3: 3, H4: 4 }
const subHalfLabel: Record<string, string> = { H1: '전반', H2: '후반', H3: '연장전반', H4: '연장후반' }
const findPlayer = (playerId: string) => players.value.find(item => item.playerId === playerId)
/** 잘못 저장된 교체 되돌리기 — 자리도 원래대로 돌려놓는다(DidInput.vue 의 undoSub 와 동일 로직). 확정은 Submit 에서. */
function undoSub(index: number) {
  if (subSaving.value) return
  const s = game.value.subs[index]
  if (!s) return
  if (game.value.halfStatus === 'H1_done') {
    if (subSaveError.value) return
    const swap = (sub: SubRecord) => {
      const entries = Object.entries(game.value.assigned)
      const outSlot = entries.find(([, player]) => player === sub.outPlayer)?.[0]
      const inSlot = entries.find(([, player]) => player === sub.inPlayer)?.[0]
      if (outSlot && inSlot) game.value.assigned = { ...game.value.assigned, [outSlot]: sub.inPlayer, [inSlot]: sub.outPlayer }
    }
    game.value.subs.slice(index).reverse().forEach(swap)
    game.value.subs = game.value.subs.filter((_, i) => i !== index)
    game.value.subs.slice(index).forEach(swap)
    void saveImmediateSub()
    return
  }
  const entries = Object.entries(game.value.assigned)
  const inSlot = entries.find(([, idx]) => idx === s.inPlayer)?.[0]
  const outSlot = entries.find(([, idx]) => idx === s.outPlayer)?.[0]
  if (inSlot && outSlot) {
    game.value.assigned = { ...game.value.assigned, [inSlot]: s.outPlayer, [outSlot]: s.inPlayer }
  }
  game.value.subs = game.value.subs.filter((_, i) => i !== index)
}
</script>

<template>
  <div class="page">
    <div class="bg" />
    <div v-if="subSaveError && game.halfStatus === 'H1_done'" class="lifecycleError" role="alert">{{ subSaveError }} <button type="button" :disabled="subSaving" @click="saveImmediateSub">다시 저장</button></div>
    <button type="button" class="topBack" :class="{ overLoading: !lobbyReady }" @click="returnTo('/schedule')">← 경기 선택</button>
    <div v-if="!lobbyReady" class="lobbyLoading" role="status" aria-live="polite">
      <span class="lobbySpinner" />
      <span>경기 정보를 불러오는 중…</span>
    </div>
    <div class="frame">
      <aside class="sidebar">
        <div class="sidebarFixed">
          <div class="matchDate">{{ match.date.replaceAll('-', '.') }}</div>
          <!-- 날짜 아래에 경기 시간·리그·라운드와 경기장을 모아 보여준다 -->
          <div class="teamPick">{{ match.time }} · {{ match.league }} · {{ match.round }}</div>
          <div class="teamPick teamPickStadium">{{ match.stadium }}</div>
          <div class="teams">
            <button class="club" :class="{ active: game.team === 'home' }"
              :disabled="!canSwitchInputTeam || lifecycleBusy" @click="pickTeam('home')">
              <img v-if="teamCrests.home" class="crestImg" :src="teamCrests.home" alt="" @error="teamCrests.home = null">
              <div v-else-if="teamCrests.home === undefined" class="crestImg crestSkeleton" aria-hidden="true" />
              <div v-else class="crest">{{ match.home.slice(0, 1) }}</div><span>{{ match.home }}</span>
            </button>
            <!-- 가운데 VS 자리에 스코어와 경기 상태(전반 종료 등)를 둔다 -->
            <div class="versus">
              <div class="score">{{ lobbyScore?.home ?? game.homeScore }} : {{ lobbyScore?.away ?? game.awayScore }}</div>
              <div class="status">{{ statusLabel }}</div>
            </div>
            <button class="club" :class="{ active: game.team === 'away' }"
              :disabled="!canSwitchInputTeam || lifecycleBusy" @click="pickTeam('away')">
              <img v-if="teamCrests.away" class="crestImg" :src="teamCrests.away" alt="" @error="teamCrests.away = null">
              <div v-else-if="teamCrests.away === undefined" class="crestImg crestSkeleton" aria-hidden="true" />
              <div v-else class="crest">{{ match.away.slice(0, 1) }}</div><span>{{ match.away }}</span>
            </button>
          </div>
          <div class="kpiHalfToggle">
            <button :class="{ active: kpiHalf === 'all' }" @click="kpiHalf = 'all'">전체</button>
            <button :class="{ active: kpiHalf === 'H1' }" @click="kpiHalf = 'H1'">전반</button>
            <button :class="{ active: kpiHalf === 'H2' }" @click="kpiHalf = 'H2'">후반</button>
          </div>
          <div class="kpis" :class="{ kpisLoading: !dashboardKpiLoaded[kpiHalf] }">
            <div v-if="!dashboardKpiLoaded[kpiHalf]" class="kpiLoadingOverlay" role="status" aria-live="polite">
              <span class="kpiSpinner" />
              <span>Data 불러오는 중…</span>
            </div>
            <template v-for="key in kpis" :key="key">
              <div class="kpiRow" :class="{ clickable: isKpiDetailKey(key), open: kpiDetailOpen === key }"
                @click="toggleKpiDetail(key)">
                <span class="kpiVal kpiValH" :class="game.team === 'home' ? 'mine' : 'other'"><template v-if="dashboardKpiLoaded[kpiHalf]">{{ displayedKpis.H[key] }}{{ isPercentKpi(key) ? '%' : '' }}<span v-if="key === 'Goal' && displayedKpis.H.OG" class="ogCount">({{ displayedKpis.H.OG }})</span></template><template v-else>–</template></span><b>{{ key }}<i v-if="isKpiDetailKey(key)" class="toggleArrow" :class="{ open: kpiDetailOpen === key }">▾</i></b><span class="kpiVal kpiValA" :class="game.team === 'away' ? 'mine' : 'other'"><template v-if="dashboardKpiLoaded[kpiHalf]">{{ displayedKpis.A[key] }}{{ isPercentKpi(key) ? '%' : '' }}<span v-if="key === 'Goal' && displayedKpis.A.OG" class="ogCount">({{ displayedKpis.A.OG }})</span></template><template v-else>–</template></span>
              </div>
              <div v-if="kpiDetailOpen === key" class="errDetail shotDetail">
                <span v-if="kpiDetailLoading" class="errDetailEmpty">기록 시간 불러오는 중…</span>
                <span v-else-if="kpiDetailError" class="errDetailEmpty">{{ kpiDetailError }}</span>
                <div v-else-if="kpiDetailTimes.length" class="errDetailGrid">
                  <span v-for="(g, i) in kpiDetailTimes" :key="i" class="errDetailItem" :class="{ dtpItem: g.dtp, ogItem: g.og }">{{ g.half }} {{ g.time }}{{ i <
                    kpiDetailTimes.length - 1 ? ',' : '' }}</span>
                </div>
                <div v-if="key === 'Shoot' && kpiDetailTimes.some(g => g.dtp)" class="dtpLegend"><i />DTP 슈팅</div>
                <div v-if="key === 'Goal' && kpiDetailTimes.some(g => g.og)" class="dtpLegend ogLegend"><i />자책골</div>
                <span v-if="!kpiDetailLoading && !kpiDetailError && !kpiDetailTimes.length" class="errDetailEmpty">{{ key === 'Goal' ? '골 기록 없음' : key === 'DTP' ? 'DTP 기록 없음' : '슈팅 기록 없음' }}</span>
              </div>
            </template>
          </div>
        </div>
        <div class="kpiErrors">
          <div class="errRow" :class="{ has: kpiErrors.eTime > 0, open: errorDetailOpen === 'time' }"
            @click="toggleErrorDetail('time')"><span>Error-Time<i class="toggleArrow" :class="{ open: errorDetailOpen === 'time' }">▾</i></span><b>{{ kpiErrors.eTime }}개</b></div>
          <div v-if="errorDetailOpen === 'time'" class="errDetail">
            <div v-if="kpiErrors.timeList.length" class="errDetailGrid">
              <span v-for="(g, i) in kpiErrors.timeList" :key="i" class="errDetailItem">{{ g.half }} {{ g.time }}{{ i <
                kpiErrors.timeList.length - 1 ? ',' : '' }}</span>
            </div>
            <span v-else class="errDetailEmpty">중복된 시간 없음</span>
          </div>
          <div class="errRow" :class="{ has: kpiErrors.ePlayer > 0, open: errorDetailOpen === 'player' }"
            @click="toggleErrorDetail('player')"><span>Error-Player<i class="toggleArrow" :class="{ open: errorDetailOpen === 'player' }">▾</i></span><b>{{ kpiErrors.ePlayer }}개</b></div>
          <div v-if="errorDetailOpen === 'player'" class="errDetail">
            <div v-if="kpiErrors.playerList.length" class="errDetailGrid">
              <span v-for="(p, i) in kpiErrors.playerList" :key="i" class="errDetailItem">{{ p.half }} {{ p.time }}{{ i
                < kpiErrors.playerList.length - 1 ? ',' : '' }}</span>
            </div>
            <span v-else class="errDetailEmpty">선수 미입력 없음</span>
          </div>
        </div>
        <div class="sidebarFooter">
          <div class="analystInfo analystLevel" :class="{ basic: game.recorderLevel === 'basic' }">
            분석관 등급: {{ game.recorderLevel === 'basic' ? 'BASIC' : 'ADVANCED' }}
          </div>
          <div class="analystInfo analystRole" :class="{ assistant: game.participantRole !== 'primary' }">
            분석 역할: {{ roleLabel(game.participantRole) }}
          </div>
          <NuxtLink class="playerRegistrationLink" :to="{ path: '/manage/player-requests', query: { matchId: matchId, team: game.team, from: route.fullPath } }">선수 등록 요청하기</NuxtLink>
          <div v-if="roomStatus" class="sidebarRoomStatus">
            <LiveRoomStatus compact :status="roomStatus" @accept-server="acceptServer" @keep-local="keepLocal" />
          </div>
        </div>
      </aside>
      <main class="content">
        <h1>Player List</h1>
        <div class="workspace">
          <div class="topRow">
            <section class="formationPanel">
              <div class="selectBar" :class="{ open: menuOpen, locked: !matchInfoEditable }"
                @click="matchInfoEditable && (menuOpen = !menuOpen)">
                <span>{{ game.formationKey ? `${formations[game.formationKey].label} 포메이션` : '포메이션을 선택하세요'
                }}</span><span>⌄</span>
                <div v-if="menuOpen" class="menu" @click.stop>
                  <div v-for="(f, key) in formations" :key="key" class="menuItem" @click="pickFormation(key)">{{ f.label
                  }}</div>
                </div>
              </div>
              <div class="pitch" :class="{ locked: !matchInfoEditable }">
                <div v-if="!matchInfoEditable" class="lockBadge">
                  {{ game.halfStatus === 'final' ? '최종 갱신 완료' : '경기 정보 변경 잠금' }}
                </div>
                <div class="halfway" />
                <div class="centerCircle" />
                <div class="penaltyArc" />
                <div class="penaltyBox" />
                <div class="penaltySpot" />
                <div class="goalBox" />
                <div class="goalPost" />
                <div class="cornerArc left" />
                <div class="cornerArc right" />
                <template v-if="game.formationKey">
                  <button v-for="(s, i) in outfieldSlots" :key="`o${i}`" class="slot"
                    :class="[{ active: activeSlot === `o${i}`, filled: game.assigned[`o${i}`] !== undefined }, playerAt(`o${i}`)?.pos?.toLowerCase()]"
                    :style="{ left: s.x + '%', top: s.y + '%' }" :disabled="!matchInfoEditable"
                    @click="clickSlot(`o${i}`)" @dblclick.prevent="removeFromSlot(`o${i}`)" @dragover.prevent
                    @drop="onDrop(`o${i}`)">{{ playerAt(`o${i}`)?.no ?? '' }}</button>
                  <button class="slot gk"
                    :class="{ active: activeSlot === 'gk', filled: game.assigned['gk'] !== undefined }"
                    :style="{ left: gkSlot.x + '%', top: gkSlot.y + '%' }" :disabled="!matchInfoEditable"
                    @click="clickSlot('gk')" @dblclick.prevent="removeFromSlot('gk')" @dragover.prevent
                    @drop="onDrop('gk')">{{ playerAt('gk')?.no ?? 'GK' }}</button>
                </template>
                <div v-else class="shirt" />
              </div>
              <div v-if="game.formationKey" class="benchHeader">
                <span>후보</span><b>{{ benchFilledCount }} / {{ BENCH_COUNT }}</b>
              </div>
              <div v-if="game.formationKey" class="bench" :class="{ dragging: benchDragging, locked: !matchInfoEditable }"
                @wheel.prevent="scrollBenchHorizontally" @pointerdown="startBenchDrag" @pointermove="moveBenchDrag"
                @pointerup="endBenchDrag" @pointercancel="endBenchDrag" @click.capture="suppressBenchClickAfterDrag">
                <button v-for="id in benchIds" :key="id" class="slot benchSlot"
                  :class="[{ active: activeSlot === id, filled: game.assigned[id] !== undefined }, playerAt(id)?.pos?.toLowerCase()]"
                  :disabled="!matchInfoEditable" @click="clickSlot(id)" @dblclick.prevent="removeFromSlot(id)"
                  @dragover.prevent @drop="onDrop(id)">{{ playerAt(id)?.no ?? '' }}</button>
              </div>
            </section>
            <section class="playerPanel" :class="{ subMode: subOpen }" ref="playerPanelRef">
              <template v-if="!subOpen">
                <div class="tabs">
                  <button :class="{ off: sortKey !== 'position' }" @click="sortKey = 'position'">Position</button>
                  <button :class="{ off: sortKey !== 'number' }" @click="sortKey = 'number'">Number</button>
                  <button :class="{ off: sortKey !== 'name' }" @click="sortKey = 'name'">Name</button>
                </div>
                <div class="playerGrid" :style="{ gridTemplateRows: `repeat(${playerGridRows}, 1fr)` }">
                  <button v-for="{ p, id } in sortedPlayers" :key="id" class="player"
                    :class="[p.pos?.toLowerCase(), { used: usedPlayerIds.has(id), pickable: !usedPlayerIds.has(id) }]"
                    :draggable="matchInfoEditable && !usedPlayerIds.has(id)"
                    :disabled="!matchInfoEditable || usedPlayerIds.has(id)" @click="pickPlayer(id)"
                    @dragstart="onDragStart(id)"><strong>{{ p.no }}</strong><span>{{ p.name }}</span></button>
                  <div v-for="i in playerGridFillers" :key="`e${i}`" class="player empty" />
                </div>
                <div class="legend"><span class="gk">GK</span><span class="fw">FW</span><span class="mf">MF</span><span
                    class="df">DF</span></div>
              </template>

              <!-- 선수 교체: 좌 = OUT(선발), 우 = IN(후보) -->
              <template v-else>
                <div class="tabs subTabs">
                  <h2 class="subTitle"><span class="subTitleIcon">⇄</span>선수 교체</h2>
                  <button type="button" class="subClose" aria-label="닫기" :disabled="subSaving" @click="cancelSub">✕</button>
                </div>
                <div class="subTimeRow">
                  <span>교체 시각</span>
                  <button class="subTimeBtn" @click="bumpSubMinute(-1)">−</button>
                  <strong>{{ formatMatchMinute(subTimeTotal, subMoment()?.half ?? 'H1') }}</strong>
                  <button class="subTimeBtn" @click="bumpSubMinute(1)">＋</button>
                  <b>:</b>
                  <button class="subTimeBtn" @click="bumpSubSecond(-1)">−</button>
                  <strong>{{ String(subTimeSecond).padStart(2, '0') }}</strong>
                  <button class="subTimeBtn" @click="bumpSubSecond(1)">＋</button>
                </div>
                <div class="subCols">
                  <div class="subCol">
                    <div class="subColHead out">선발</div>
                    <div class="subList" @dragover.prevent>
                      <button v-for="s in starterSlots" :key="s.id" class="subItem"
                        :class="[s.p?.pos?.toLowerCase(), { on: subOut === s.id, dragging: subDragId === s.id }]"
                        draggable="true" @click="pickOut(s.id)" @dragstart="onSubDragStart(s.id)"
                        @dragend="subDragId = null" @dragover.prevent @drop="onSubDrop(s.id)"><strong>{{ s.p?.no
                        }}</strong><span>{{ s.p?.name }}</span><span v-if="isSubbedIn(s.id)" class="subTag in">In</span><i
                          v-if="cardForPlayer(game.assigned[s.id]!).some(c => c.card === 'R')" class="cardMark r" /><i
                          v-else-if="cardForPlayer(game.assigned[s.id]!).length" class="cardMark y" /></button>
                    </div>
                  </div>
                  <div class="subCol">
                    <div class="subColHead in">후보</div>
                    <div class="subList" @dragover.prevent>
                      <button v-for="s in benchSlots" :key="s.id" class="subItem"
                        :class="[s.p?.pos?.toLowerCase(), { on: subIn === s.id, dragging: subDragId === s.id, done: isSubbedOut(s.id) }]"
                        :disabled="isSubbedOut(s.id)" :draggable="!isSubbedOut(s.id)" @click="pickIn(s.id)"
                        @dragstart="onSubDragStart(s.id)" @dragend="subDragId = null" @dragover.prevent
                        @drop="onSubDrop(s.id)"><strong>{{ s.p?.no }}</strong><span>{{ s.p?.name }}</span><span
                          v-if="isSubbedOut(s.id)" class="subTag out">Out</span></button>
                      <div v-if="!benchSlots.length" class="subEmpty">후보 선수가 없습니다</div>
                    </div>
                  </div>
                </div>

                <div class="subHistory">
                  <div class="subHistHead">
                    <span class="hHalf">Half</span>
                    <span class="hTime">Time</span>
                    <span class="hP">In</span>
                    <span class="hP">Out</span>
                    <span class="hAct"></span>
                  </div>
                  <div ref="subHistBody" class="subHistBody">
                    <div v-if="!game.subs.length && !pendingSubs.length" class="subHistEmpty">교체 기록이 없습니다.</div>
                    <div v-for="(s, i) in game.subs" :key="`saved${i}`" class="subHistRow">
                      <span class="hHalf">{{ subHalfLabel[s.half] }}</span>
                      <span class="hTime">{{ formatMatchClock(s.seconds, s.half) }}</span>
                      <span class="hP inP"><b v-if="findPlayer(s.inPlayer)" class="histNo">{{
                        findPlayer(s.inPlayer)!.no }}</b>{{ findPlayer(s.inPlayer)?.name ?? '-' }}</span>
                      <span class="hP outP"><b v-if="findPlayer(s.outPlayer)" class="histNo">{{
                        findPlayer(s.outPlayer)!.no }}</b>{{ findPlayer(s.outPlayer)?.name ?? '-' }}</span>
                      <span class="hAct"><button class="subUndo" @click="undoSub(i)">취소</button></span>
                    </div>
                    <div v-for="(s, i) in pendingSubs" :key="`pending${i}`" class="subHistRow pending">
                      <span class="hHalf">{{ subHalfLabel[s.half] }}</span>
                      <span class="hTime">{{ formatMatchClock(s.seconds, s.half) }}</span>
                      <span class="hP inP"><b v-if="findPlayer(s.inPlayer)" class="histNo">{{
                        findPlayer(s.inPlayer)!.no }}</b>{{ findPlayer(s.inPlayer)?.name ?? '-' }}</span>
                      <span class="hP outP"><b v-if="findPlayer(s.outPlayer)" class="histNo">{{
                        findPlayer(s.outPlayer)!.no }}</b>{{ findPlayer(s.outPlayer)?.name ?? '-' }}</span>
                      <span class="hAct"><button class="subUndo" @click="cancelPendingSub(i)">취소</button></span>
                    </div>
                  </div>
                </div>

                <div class="subActions" :class="{ twoActions: game.halfStatus === 'H1_done' }">
                  <button class="subCancel" :disabled="subSaving" @click="cancelSub">Close</button>
                  <button class="subQueue" :disabled="!canAddSub || subSaving || (game.halfStatus === 'H1_done' && !!subSaveError)" @click="addSub">목록추가</button>
                  <button v-if="game.halfStatus !== 'H1_done'" class="subSave" :disabled="subSaving" @click="saveSub">{{ subSaving ? '저장 중…' : 'Submit' }}</button>
                </div>
                <p v-if="subSaveError && game.halfStatus !== 'H1_done'" class="lifecycleError" role="alert">{{ subSaveError }}</p>
              </template>
            </section>
          </div>
          <div class="bottomRow">
            <section class="fieldChoice">
              <h2>진영선택</h2>
              <div class="miniPitch">
                <div class="miniHalf" />
                <div class="miniCircle" />
                <div class="miniPenalty left" />
                <div class="miniPenalty right" />
                <div class="miniGoal left" />
                <div class="miniGoal right" />
                <div class="miniBox leftBox" :class="{ active: game.side === 'left', locked: !matchInfoEditable }"
                  @click="matchInfoEditable && (game.side = 'left')" />
                <div class="miniBox rightBox" :class="{ active: game.side === 'right', locked: !matchInfoEditable }"
                  @click="matchInfoEditable && (game.side = 'right')" />
              </div>
            </section>
            <section class="toolPanel" ref="grassPanelRef">
              <div class="toolGrid">
                <button class="toolBtn" :class="{ on: grassOpen }" :disabled="!matchInfoEditable" @click="openGrass">
                  <span class="toolIcon grassIcon" :style="{ background: grassBg }" />
                  <span class="toolLabel">잔디선택</span>
                </button>
                <button type="button" class="toolBtn" :class="{ on: subOpen }" :disabled="!matchInfoEditable" @click.stop="openSub" @pointerup.stop>
                  <span class="toolIcon subIcon">⇄</span>
                  <span class="toolLabel">선수교체</span>
                </button>
              </div>

              <div v-if="grassOpen" class="grassPop">
                <div class="popRow">
                  <span class="popLabel">패턴</span>
                  <div class="popOpts">
                    <button v-for="option in GRASS_PATTERNS" :key="option.value" type="button" class="popBtn"
                      :class="{ on: game.grassPattern === option.value }" :disabled="grassSaving"
                      @click="setMatchGrass(option.value, game.grassLines)">{{ option.label }}</button>
                  </div>
                </div>
                <div class="popRow">
                  <span class="popLabel">줄 수</span>
                  <div class="popOpts">
                    <button v-for="lines in GRASS_LINE_OPTIONS" :key="lines" type="button" class="popBtn"
                      :class="{ on: game.grassPattern !== 0 && game.grassLines === lines }" :disabled="grassSaving || game.grassPattern === 0"
                      @click="setMatchGrass(game.grassPattern, lines)">{{ lines }}줄</button>
                  </div>
                </div>
                <div class="popPreview" :style="{ background: grassBg }" />
                <p class="grassSource">{{ grassOverridden ? `이 경기만 적용 · ${grassLabel(game.grassPattern, game.grassLines)}` : `구장 기본값 · ${grassLabel(game.grassPattern, game.grassLines)}` }}</p>
                <p v-if="grassError" class="grassErr" role="alert">{{ grassError }}</p>
                <div class="popActions">
                  <button v-if="grassOverridden" type="button" class="popReset" :disabled="grassSaving" @click="resetMatchGrass">구장 기본값으로</button>
                  <button type="button" class="popOk" @click="grassOpen = false">닫기</button>
                </div>
              </div>
            </section>
            <section class="startPanel">
              <template v-if="game.halfStatus === 'ready'">
                <div v-if="game.recorderLevel === 'advanced' && game.lifecycleControl" class="modeToggle">
                  <button class="modeBtn" :class="{ on: game.inputMode === '분석' }" :disabled="lifecycleBusy"
                    @click="game.inputMode = '분석'">분석<small>정지 가능</small></button>
                  <button class="modeBtn" :class="{ on: game.inputMode === '실시간' }" :disabled="lifecycleBusy"
                    @click="game.inputMode = '실시간'">실시간<small>정지 불가</small></button>
                </div>
                <p>세팅 저장 시 주 분석관으로 확정됩니다.<br><b>입장하면 경기 시간이 흐르기 시작합니다.</b></p>
                <p v-if="matchInfoEditMode" class="draftNotice">라인업 · 포메이션 · 진영 선택 변경 중입니다.</p>
                <div v-if="game.lifecycleControl" class="halfActions">
                  <button v-if="canToggleMatchInfoEdit" :class="matchInfoEditMode ? 'startBtn' : 'editBtn'" :disabled="lifecycleBusy"
                    @click="toggleMatchInfoEdit">{{ matchInfoEditMode ? (lifecycleBusy ? '저장 중…' : '변경 완료') : '경기 정보 변경' }}</button>
                  <button v-if="matchInfoEditMode" class="editBtn cancelEditBtn" :disabled="lifecycleBusy" @click="cancelMatchInfoEdit">변경 취소</button>
                  <button v-if="!matchInfoEditMode" class="startBtn" :disabled="!bootstrapApplied || !canStart || lifecycleBusy" @click="startFirstHalf">{{ lifecycleBusy ? '처리 중…' : setupSaved ? '전반전 입장' : '세팅 저장' }}</button>
                </div>
                <button v-else class="startBtn" :disabled="lifecycleBusy" @click="enterAsAssistant">{{ roleLabel(game.participantRole) }} 참여</button>
              </template>
              <template v-else-if="game.halfStatus === 'H1_done'">
                <p>전반 기록을 확인하세요<br><b>기록을 수정하거나 후반전을 시작할 수 있습니다.</b></p>
                <p v-if="game.recorderLevel === 'basic' && game.participantRole === 'primary'" class="draftNotice">BASIC 주 분석관 기록은 제출 후 관리자 승인 전까지 Draft에만 저장됩니다.</p>
                <p v-if="matchInfoEditMode" class="draftNotice">라인업 · 포메이션 · 진영 선택 변경 중입니다.</p>
                <div class="halfActions">
                  <button v-if="canToggleMatchInfoEdit" :class="matchInfoEditMode ? 'startBtn' : 'editBtn'" :disabled="lifecycleBusy"
                    @click="toggleMatchInfoEdit">{{ matchInfoEditMode ? (lifecycleBusy ? '저장 중…' : '변경 완료') : '경기 정보 변경' }}</button>
                  <button v-if="matchInfoEditMode" class="editBtn cancelEditBtn" :disabled="lifecycleBusy" @click="cancelMatchInfoEdit">변경 취소</button>
                  <button v-if="!matchInfoEditMode" class="editBtn" :disabled="lifecycleBusy" @click="editHalf()">수정</button>
                  <button v-if="game.lifecycleControl && !matchInfoEditMode" class="startBtn" :disabled="!bootstrapApplied || !canStart || lifecycleBusy" @click="startSecondHalf">{{ lifecycleBusy ? '처리 중…' : setupSaved ? '후반전 입장' : '세팅 저장' }}</button>
                </div>
              </template>
              <template v-else-if="game.halfStatus === 'H2_done'">
                <p>후반 기록을 확인하세요<br><b>{{ game.lifecycleControl ? '기록을 수정하거나 처리할 수 있습니다.' : '전반 또는 후반 기록을 수정할 수 있습니다.' }}</b></p>
                <p v-if="game.recorderLevel === 'basic' && game.participantRole === 'primary'" class="draftNotice">제출하면 관리자 승인 대기 Draft로 유지됩니다.</p>
                <p v-if="matchInfoEditMode" class="draftNotice">라인업 · 포메이션 · 진영 선택 변경 중입니다.</p>
                <div class="halfActions" :class="{ pairRow: !matchInfoEditMode }">
                  <button v-if="canToggleMatchInfoEdit" :class="matchInfoEditMode ? 'startBtn' : 'editBtn'" :disabled="lifecycleBusy"
                    @click="toggleMatchInfoEdit">{{ matchInfoEditMode ? (lifecycleBusy ? '저장 중…' : '변경 완료') : '경기 정보 변경' }}</button>
                  <button v-if="matchInfoEditMode" class="editBtn cancelEditBtn" :disabled="lifecycleBusy" @click="cancelMatchInfoEdit">변경 취소</button>
                  <div v-if="!matchInfoEditMode" class="halfEditPair">
                    <button class="editBtn" :class="{ entering: enteringEditHalf === '전반' }" :disabled="lifecycleBusy || !!enteringEditHalf || game.h1Locked"
                      @click="editHalf('전반')"><span v-if="enteringEditHalf === '전반'" class="enterSpinner" />{{ enteringEditHalf === '전반' ? '전반 불러오는 중…' : '전반 수정' }}</button>
                    <button class="editBtn" :class="{ entering: enteringEditHalf === '후반' }" :disabled="lifecycleBusy || !!enteringEditHalf || game.h2Locked"
                      @click="editHalf('후반')"><span v-if="enteringEditHalf === '후반'" class="enterSpinner" />{{ enteringEditHalf === '후반' ? '후반 불러오는 중…' : '후반 수정' }}</button>
                  </div>
                  <button v-if="game.lifecycleControl && !matchInfoEditMode" class="startBtn" :disabled="lifecycleBusy || (roomStatus?.finalizationPending && !roomStatus?.finalizationRetryRequired)" @click="finishMatch">{{ game.recorderLevel ===
                    'basic' ? '제출' : '최종 갱신' }}</button>
                </div>
              </template>
              <template v-else-if="isPaused">
                <p>{{ pausedHalf }} 기록이 대기 중입니다<br><b>{{ pausedClock }} 시점부터 이어서 입력합니다.</b></p>
                <p v-if="matchInfoEditMode" class="draftNotice">라인업 · 포메이션 · 진영 선택 변경 중입니다.</p>
                <div class="halfActions">
                  <button :class="matchInfoEditMode ? 'startBtn' : 'editBtn'" :disabled="lifecycleBusy" @click="toggleMatchInfoEdit">{{ matchInfoEditMode ? (lifecycleBusy ? '저장 중…' : '변경 완료') : '경기 정보 변경' }}</button>
                  <button v-if="matchInfoEditMode" class="editBtn cancelEditBtn" :disabled="lifecycleBusy" @click="cancelMatchInfoEdit">변경 취소</button>
                  <button v-if="!matchInfoEditMode" class="startBtn" :disabled="lifecycleBusy" @click="reenterHalf">{{
                    pausedHalf }}전 입장</button>
                </div>
              </template>
              <template v-else>
                <p v-if="!lobbyParticipantReady && !lifecycleError">참여 권한 확인 중…</p>
                <p v-else-if="lobbyParticipantReady">{{ !game.lifecycleControl ? '분석 협업 종료' : (game.recorderLevel === 'basic' ? '관리자 승인 대기' : statusLabel) }}</p>
                <p v-if="game.recorderLevel === 'basic' && game.participantRole === 'primary'" class="draftNotice">관리자 페이지에서 RAW 승격 전까지 Draft만 유지됩니다.</p>
                <p v-if="matchInfoEditMode" class="draftNotice">라인업 · 포메이션 · 진영 선택 변경 중입니다.</p>
                <div v-if="lobbyParticipantReady" class="halfActions" :class="{ pairRow: !matchInfoEditMode }">
                  <button v-if="canToggleMatchInfoEdit" :class="matchInfoEditMode ? 'startBtn' : 'editBtn'" :disabled="lifecycleBusy"
                    @click="toggleMatchInfoEdit">{{ matchInfoEditMode ? (lifecycleBusy ? '저장 중…' : '변경 완료') : '경기 정보 변경' }}</button>
                  <button v-if="matchInfoEditMode" class="editBtn cancelEditBtn" :disabled="lifecycleBusy" @click="cancelMatchInfoEdit">변경 취소</button>
                  <div v-if="!matchInfoEditMode" class="halfEditPair">
                    <button class="editBtn" :class="{ entering: enteringEditHalf === '전반' }" :disabled="lifecycleBusy || !!enteringEditHalf"
                      @click="editFinal('전반')"><span v-if="enteringEditHalf === '전반'" class="enterSpinner" />{{ enteringEditHalf === '전반' ? '전반 불러오는 중…' : '전반 수정' }}</button>
                    <button class="editBtn" :class="{ entering: enteringEditHalf === '후반' }" :disabled="lifecycleBusy || !!enteringEditHalf"
                      @click="editFinal('후반')"><span v-if="enteringEditHalf === '후반'" class="enterSpinner" />{{ enteringEditHalf === '후반' ? '후반 불러오는 중…' : '후반 수정' }}</button>
                  </div>
                  <p v-if="roomStatus?.finalizationPending && !roomStatus?.finalizationRetryRequired" role="status">최종 갱신 중…</p>
                  <button v-if="!matchInfoEditMode && game.lifecycleControl && game.recorderLevel === 'advanced' && roomStatus?.finalizationRetryRequired"
                    class="startBtn" :disabled="lifecycleBusy" @click="finishMatch">최종 갱신 재시도</button>
                </div>
              </template>
              <p v-if="lifecycleError" class="lifecycleError">{{ lifecycleError }}</p>
              <small v-if="matchId" class="matchIdTag">matchId: {{ matchId }}</small>
            </section>
          </div>
        </div>
      </main>
    </div>

    <div v-if="confirmDialog" class="confirmOverlay" @pointerdown.self="closeConfirm(false)">
      <div class="confirmBox" role="dialog" aria-modal="true">
        <div class="confirmTitle">{{ confirmDialog.title }}</div>
        <div v-if="confirmDialog.message" class="confirmMessage">{{ confirmDialog.message }}</div>
        <div class="confirmBtns">
          <button class="confirmCancel" @click="closeConfirm(false)">취소</button>
          <button class="confirmOk" @click="closeConfirm(true)">{{ confirmDialog.okLabel }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
* {
  box-sizing: border-box
}

/* 확인 팝업 — 태블릿 터치 기준: hover 없이 :active 로 눌림 표시, 버튼은 크게 */
.confirmOverlay {
  position: fixed;
  inset: 0;
  z-index: 100;
  display: grid;
  place-items: center;
  background: rgba(0, 0, 0, .6)
}

.confirmBox {
  width: 500px;
  max-width: calc(100vw - 32px);
  padding: 32px 30px 24px;
  border: 1px solid rgba(255, 255, 255, .12);
  border-radius: 10px;
  background: #2a2b2e;
  box-shadow: 0 16px 40px rgba(0, 0, 0, .5)
}

.confirmTitle {
  color: #fff;
  font-size: 21px;
  font-weight: 800;
  text-align: center
}

.confirmMessage {
  margin-top: 12px;
  color: rgba(255, 255, 255, .65);
  font-size: 16px;
  line-height: 1.5;
  text-align: center;
  white-space: pre-line
}

.confirmBtns {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin-top: 26px
}

.confirmBtns button {
  height: 56px;
  border-radius: 8px;
  font-size: 17px;
  font-weight: 800;
  cursor: pointer
}

.confirmCancel {
  border: 1px solid rgba(255, 255, 255, .15);
  background: #252629;
  color: #ddd
}

.confirmOk {
  border: 1px solid #f0b429;
  background: #f0b429;
  color: #191919
}

.confirmCancel:active {
  background: #3d4249
}

.confirmOk:active {
  background: #d99e1c
}

button {
  font: inherit
}

.page {
  width: 1280px;
  height: 800px;
  padding: 0;
  display: grid;
  place-items: center;
  overflow: hidden;
  position: relative;
  background: #303134;
  color: #fff;
  font-family: Arial, "Noto Sans KR", sans-serif
}

.bg {
  position: absolute;
  inset: 0;
  background: radial-gradient(1200px 500px at 50% 25%, rgba(255, 255, 255, .08), transparent 60%), radial-gradient(900px 400px at 20% 70%, rgba(111, 159, 186, .09), transparent 55%), radial-gradient(900px 400px at 80% 70%, rgba(241, 180, 0, .08), transparent 55%), linear-gradient(180deg, rgba(0, 0, 0, .04), rgba(0, 0, 0, .12))
}

.lobbyLoading {
  position: absolute;
  inset: 0;
  z-index: 40;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 14px;
  /* 화면 위에 반투명으로 덮어 뒤 화면은 보이되 누를 수는 없게 한다. */
  background: rgba(24, 25, 28, .62);
  backdrop-filter: blur(1.5px);
  color: rgba(255, 255, 255, .86);
  font-size: 15px;
  font-weight: 700
}

.lobbySpinner {
  width: 36px;
  height: 36px;
  border: 3px solid rgba(255, 255, 255, .15);
  border-top-color: #f0b429;
  border-radius: 50%;
  animation: lobbySpin .8s linear infinite
}

@keyframes lobbySpin {
  to {
    transform: rotate(360deg)
  }
}

/* 로딩이 길어져도 일정 화면으로 나갈 수 있게 로딩 화면 위에 둔다. */
.topBack.overLoading {
  z-index: 41
}

.topBack {
  position: absolute;
  z-index: 2;
  top: 6px;
  right: 16px;
  height: 30px;
  padding: 0 10px;
  border: 1px solid rgba(255, 255, 255, .22);
  border-radius: 4px;
  background: #252629;
  color: rgba(255, 255, 255, .86);
  font-size: 12px;
  font-weight: 800;
  cursor: pointer
}

.topBack:hover {
  border-color: #f0b429;
  color: #f0b429
}

.frame {
  position: relative;
  width: 1280px;
  height: 800px;
  border-radius: 0;
  display: grid;
  grid-template-columns: 266px 1014px;
  overflow: hidden;
  border: 1px solid rgba(255, 255, 255, .08);
  background: #303134;
  backdrop-filter: blur(8px);
  box-shadow: 0 18px 60px rgba(0, 0, 0, .3)
}

.sidebar {
  padding: 12px 12px 18px;
  border-right: 1px solid rgba(255, 255, 255, .06);
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden
}

.sidebarFixed,
.sidebarFooter {
  flex: 0 0 auto;
  min-height: 0
}

/* 분석관 등급·역할·저장 상태는 남는 공간 아래, 사이드바 맨 아래에 붙인다 */
.sidebarFooter {
  margin-top: auto
}

.sidebarRoomStatus {
  margin-top: 6px;
  max-height: 96px;
  overflow-y: auto;
  border: 1px solid rgba(255, 255, 255, .07);
  border-radius: 4px;
  color: rgba(255, 255, 255, .65);
}

.sidebarRoomStatus :deep(.liveRoomStatus.compact) {
  grid-template-columns: minmax(0, 1fr);
  max-height: none;
  color: inherit;
}

.matchDate {
  text-align: center;
  font-size: 16px;
  line-height: 22px;
  font-weight: 900;
  color: rgba(255, 255, 255, .85)
}

.teamPick {
  margin-top: 8px;
  text-align: center;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: .03em;
  color: rgba(255, 255, 255, .7)
}

.teamPickStadium {
  margin-top: 2px
}

.teams {
  height: 92px;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  gap: 6px;
  align-items: center;
  border-bottom: 1px solid rgba(255, 255, 255, .08)
}

.club {
  min-width: 0;
  display: grid;
  justify-items: center;
  gap: 7px;
  font-size: 10px;
  font-weight: 800;
  text-align: center;
  color: rgba(255, 255, 255, .85);
  background: none;
  border: 1px solid transparent;
  border-radius: 6px;
  padding: 6px 4px;
  /* 선택 테두리가 칸 끝까지 꽉 차 보이지 않게 가로만 살짝 줄인다 */
  width: 88%;
  justify-self: center;
  cursor: pointer
}

.club:hover {
  background: rgba(255, 255, 255, .04)
}

.club.active {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .1)
}

.crest {
  width: 30px;
  height: 34px;
  display: grid;
  place-items: center;
  border-radius: 45% 45% 55% 55%;
  font-size: 9px;
  font-weight: 900;
  color: white;
  border: 2px solid #e7d365
}

.crest {
  background: rgba(255, 255, 255, .08);
  border-color: rgba(255, 255, 255, .25);
  font-size: 13px
}

.crestImg {
  width: 30px;
  height: 34px;
  object-fit: contain
}

/* 엠블럼을 읽는 동안 방패 모양 자리에 빛이 지나가는 스켈레톤 */
.crestSkeleton {
  border-radius: 45% 45% 55% 55%;
  background: linear-gradient(100deg, rgba(255, 255, 255, .06) 30%, rgba(255, 255, 255, .16) 50%, rgba(255, 255, 255, .06) 70%) 0 0 / 300% 100%;
  animation: crestShimmer 1.2s linear infinite
}

@keyframes crestShimmer {
  from { background-position: 100% 0 }
  to { background-position: 0 0 }
}

@media (prefers-reduced-motion: reduce) {
  .crestSkeleton { animation: none }
}

.versus {
  display: grid;
  justify-items: center;
  gap: 2px
}

.score {
  text-align: center;
  white-space: nowrap;
  font-size: 20px;
  line-height: 24px;
  font-weight: 900;
  color: rgba(255, 255, 255, .9)
}

.status {
  color: rgba(241, 180, 0, .95);
  text-align: center;
  white-space: nowrap;
  font-size: 12px;
  font-weight: 800
}

.kpiHalfToggle {
  margin-top: 12px;
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px
}

.kpiHalfToggle button {
  height: 26px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .1);
  background: rgba(255, 255, 255, .03);
  color: rgba(255, 255, 255, .55);
  cursor: pointer;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .03em
}

.kpiHalfToggle button.active {
  background: rgba(240, 180, 41, .12);
  border-color: rgba(240, 180, 41, .5);
  color: #f0b429
}

.kpis {
  margin-top: 6px;
  display: grid;
  gap: 4px
}

.kpiRow {
  height: 35px;
  display: grid;
  grid-template-columns: 1fr 1.15fr 1fr;
  place-items: center;
  background: rgba(255, 255, 255, .02);
  border: 1px solid rgba(255, 255, 255, .07);
  border-radius: 4px;
  color: rgba(255, 255, 255, .7);
  font-size: 15px
}

.kpiRow.clickable {
  cursor: pointer
}

/* 위에서 고른 우리 팀(금색 테두리 박스)과 같은 쪽 숫자 열을 금색으로 이어, 어느 열이 우리 팀인지 바로 보이게 한다.
   칸 전체를 채워 옅은 금색 배경을 깔고, 상대 팀 숫자는 한 톤 낮춘다. */
.kpiVal {
  align-self: stretch;
  justify-self: stretch;
  display: grid;
  grid-auto-flow: column;
  justify-content: center;
  gap: 4px;
  place-items: center
}

/* Goal 숫자에 포함된 자책골 수. 우리 팀·상대 팀 열 색과 무관하게 빨간색으로 보인다. */
.ogCount {
  color: rgba(248, 113, 113, .95);
  font-size: .85em;
  font-weight: 700
}

.kpiVal.mine {
  background: rgba(240, 180, 41, .06);
  color: rgba(240, 180, 41, .9);
  font-weight: 800
}

.kpiValH.mine {
  border-radius: 3px 0 0 3px
}

.kpiValA.mine {
  border-radius: 0 3px 3px 0
}

.kpiVal.other {
  color: rgba(255, 255, 255, .45)
}

/* KPI를 아직 못 받은 반(전체·전반·후반)은 표를 흐리게 덮고 가운데에 스피너를 띄운다.
   덮는 동안에는 행을 눌러 상세를 열 수 없다. */
.kpis.kpisLoading {
  position: relative
}

.kpis.kpisLoading .kpiRow {
  opacity: .35
}

.kpiLoadingOverlay {
  position: absolute;
  inset: 0;
  z-index: 2;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 10px;
  border-radius: 6px;
  background: rgba(24, 25, 28, .45);
  color: rgba(255, 255, 255, .8);
  font-size: 13px;
  font-weight: 700;
  letter-spacing: .02em
}

.kpiSpinner {
  width: 28px;
  height: 28px;
  border: 3px solid rgba(255, 255, 255, .15);
  border-top-color: #f0b429;
  border-radius: 50%;
  animation: lobbySpin .8s linear infinite
}

@media (prefers-reduced-motion: reduce) {
  .kpiSpinner { animation-duration: 2.4s }
}

.kpiRow.open {
  border-color: rgba(240, 180, 41, .5)
}

.shotDetail {
  margin: 0
}

/* 눌러서 시간 목록을 펼칠 수 있는 줄(DTP/Shoot/Goal, Error-Time/Player) 이름 옆 표시. 열리면 뒤집는다
   이름 글자 폭에 끼지 않게 오른쪽 바깥에 띄워, 이름이 다른 줄과 같은 가운데 정렬을 유지하게 한다. */
.kpiRow b,
.errRow span {
  position: relative
}

.toggleArrow {
  position: absolute;
  left: calc(100% + 5px);
  top: 50%;
  transform: translateY(-50%);
  font-style: normal;
  font-size: 15px;
  line-height: 1;
  opacity: .85
}

/* ▴ 글자는 폰트마다 ▾ 와 크기가 달라 보여, 같은 ▾ 를 뒤집어서 쓴다 */
.toggleArrow.open {
  transform: translateY(-50%) rotate(180deg)
}

.kpiRow b {
  font-size: 14px;
  letter-spacing: .04em;
  color: rgba(255, 255, 255, .55)
}

.kpiErrors {
  margin-top: 18px;
  display: flex;
  flex: 0 1 auto;
  flex-direction: column;
  min-height: 0;
  gap: 6px;
  overflow: hidden
}

.errRow {
  flex: 0 0 30px;
  height: 30px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 10px;
  background: rgba(255, 255, 255, .02);
  border: 1px solid rgba(255, 255, 255, .07);
  border-radius: 4px;
  color: rgba(255, 255, 255, .45);
  font-size: 12px;
  font-weight: 700;
  cursor: pointer
}

.errRow b {
  font-size: 13px;
  color: rgba(255, 255, 255, .45)
}

.errRow.has {
  background: rgba(224, 62, 62, .12);
  border-color: rgba(224, 62, 62, .5);
  color: #e05c5c
}

.errRow.has b {
  color: #e05c5c
}

.errRow.open {
  border-color: rgba(240, 180, 41, .5)
}

.errDetail {
  flex: 0 1 auto;
  min-height: 0;
  margin: -2px 0 2px;
  padding: 6px 10px;
  max-height: 118px;
  overflow-y: auto;
  overscroll-behavior: contain;
  background: rgba(0, 0, 0, .2);
  border: 1px solid rgba(255, 255, 255, .07);
  border-radius: 4px
}

.errDetail::-webkit-scrollbar {
  width: 5px
}

.errDetail::-webkit-scrollbar-thumb {
  border-radius: 4px;
  background: rgba(255, 255, 255, .24)
}

.errDetailGrid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px 6px
}

.errDetailItem {
  font-size: 13px;
  color: rgba(255, 255, 255, .6);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis
}

/* DTP 에 속한 슈팅 — Shoot 목록에서 일반 슈팅과 구분 (DTP 목록도 같은 색) */
.errDetailItem.dtpItem {
  color: rgba(45, 212, 191, .88);
  font-weight: 600
}

.dtpLegend {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 6px;
  font-size: 11px;
  color: rgba(255, 255, 255, .5)
}

.dtpLegend i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: rgba(45, 212, 191, .88)
}

/* 자책골(OWN 득점) — Goal 목록에서 빨간 계열로 구분하고, DTP 와 같은 점 범례를 단다. */
.errDetailItem.ogItem {
  color: rgba(248, 113, 113, .95);
  font-weight: 600
}

.ogLegend i {
  background: rgba(248, 113, 113, .95)
}

.errDetailEmpty {
  display: block;
  font-size: 13px;
  color: rgba(255, 255, 255, .3);
  text-align: center;
  padding: 2px 0
}

.testBtn {
  margin-top: auto;
  height: 30px;
  border-radius: 4px;
  border: 1px dashed rgba(240, 180, 41, .5);
  background: rgba(240, 180, 41, .08);
  color: #f0b429;
  cursor: pointer;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: .05em
}

.backBtn {
  margin-top: 8px;
  height: 34px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .1);
  background: rgba(255, 255, 255, .02);
  color: rgba(255, 255, 255, .75);
  cursor: pointer;
  font-size: 12px
}

.content {
  min-width: 0;
  padding: 14px 18px 18px
}

.content h1 {
  /* 제목 자리는 그대로 두고 눈에 보이는 위치만 위로 올린다(아래 내용은 움직이지 않는다) */
  transform: translateY(-8px);
  height: 28px;
  margin: 0;
  text-align: center;
  font-size: 18px;
  font-weight: 900;
  line-height: 28px;
  color: rgba(255, 255, 255, .85)
}

.workspace {
  height: calc(100% - 28px);
  display: flex;
  flex-direction: column;
  gap: 10px
}

.topRow {
  position: relative;
  flex: 2.2;
  min-height: 0;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px
}

.bottomRow {
  flex: 1;
  min-height: 0;
  max-height: 170px;
  display: grid;
  grid-template-columns: 0.7fr 1.3fr 1fr;
  gap: 10px
}

.formationPanel,
.playerPanel,
.fieldChoice,
.toolPanel,
.startPanel {
  min-width: 0;
  min-height: 0;
  padding: 12px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .08);
  background: rgba(255, 255, 255, .03)
}

.formationPanel {
  display: grid;
  grid-template-rows: 28px minmax(0, 1fr) 16px 46px;
  gap: 8px
}

.benchHeader {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: rgba(255, 255, 255, .6)
}

.benchHeader b {
  color: rgba(241, 180, 0, .95);
  font-size: 13px;
  font-weight: 800
}

.playerPanel {
  display: flex;
  flex-direction: column
}

.fieldChoice {
  display: flex;
  flex-direction: column
}

.toolPanel {
  display: flex;
  flex-direction: column;
  justify-content: center
}

.startPanel {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: center
}

.selectBar {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 10px;
  background: #f2f2f2;
  color: #252525;
  font-size: 15px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  cursor: pointer;
  user-select: none
}

.selectBar.open {
  border-radius: 4px 4px 0 0
}

.menu {
  position: absolute;
  left: 0;
  right: 0;
  top: 100%;
  z-index: 5;
  background: #fff;
  border: 1px solid rgba(255, 255, 255, .15);
  border-top: none;
  border-radius: 0 0 4px 4px;
  box-shadow: 0 8px 20px rgba(0, 0, 0, .4);
  max-height: 80vh;
  overflow-y: auto;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
  touch-action: pan-y
}

.menuItem {
  padding: 11px 12px;
  color: #252525;
  font-size: 15px;
  cursor: pointer
}

.menuItem:hover {
  background: #eef6f8
}

.pitch {
  position: relative;
  overflow: hidden;
  background: rgba(0, 0, 0, .18);
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .1)
}

.pitch.locked {
  filter: saturate(.45) brightness(.72)
}

.lockBadge {
  position: absolute;
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 4;
  padding: 5px 10px;
  border: 1px solid rgba(240, 180, 41, .5);
  border-radius: 5px;
  background: rgba(15, 17, 21, .86);
  color: #f0b429;
  font-size: 11px;
  font-weight: 900;
  pointer-events: none
}

.halfway {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 43%;
  border-bottom: 2px solid rgba(255, 255, 255, .22)
}

.centerCircle {
  position: absolute;
  width: 104px;
  height: 104px;
  border: 2px solid rgba(255, 255, 255, .22);
  border-radius: 50%;
  left: 50%;
  top: -53px;
  transform: translateX(-50%)
}

/* 페널티 에어리어 — 실제 규격 비율로 그린다.
   페널티박스 40.32×16.5m, 골에어리어 18.32×5.5m, 페널티마크 11m,
   아크 반지름 9.15m(박스 위로 3.65m, 폭 14.6m), 골대 7.32m. 아래쪽이 골라인. */
.penaltyBox {
  position: absolute;
  left: 50%;
  bottom: 0;
  transform: translateX(-50%);
  width: 58%;
  height: 24%;
  border: 2px solid rgba(255, 255, 255, .22);
  border-bottom: 0
}

.goalBox {
  position: absolute;
  left: 50%;
  bottom: 0;
  transform: translateX(-50%);
  width: 26.3%;
  height: 8%;
  border: 2px solid rgba(255, 255, 255, .22);
  border-bottom: 0
}

.penaltySpot {
  position: absolute;
  left: 50%;
  bottom: 16%;
  width: 4px;
  height: 4px;
  margin: 0 0 -2px -2px;
  border-radius: 50%;
  background: rgba(255, 255, 255, .4)
}

.penaltyArc {
  position: absolute;
  left: 50%;
  bottom: 24%;
  transform: translateX(-50%);
  width: 21%;
  height: 5.3%;
  border: 2px solid rgba(255, 255, 255, .22);
  border-bottom: 0;
  border-radius: 50% 50% 0 0 / 100% 100% 0 0
}

.goalPost {
  position: absolute;
  left: 50%;
  bottom: 0;
  transform: translateX(-50%);
  width: 10.5%;
  height: 2.6%;
  border: 2px solid rgba(255, 255, 255, .45);
  border-bottom: 0;
  background: rgba(255, 255, 255, .05)
}

.cornerArc {
  position: absolute;
  bottom: -9px;
  width: 18px;
  height: 18px;
  border: 2px solid rgba(255, 255, 255, .18);
  border-radius: 50%
}

.cornerArc.left {
  left: -9px
}

.cornerArc.right {
  right: -9px
}

.shirt {
  position: absolute;
  left: 50%;
  bottom: 47px;
  width: 46px;
  height: 37px;
  transform: translateX(-50%);
  background: #e7ecf5;
  clip-path: polygon(22% 0, 38% 10%, 62% 10%, 78% 0, 100% 25%, 82% 42%, 75% 34%, 75% 100%, 25% 100%, 25% 34%, 18% 42%, 0 25%)
}

.bench {
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 8px;
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
  -ms-overflow-style: none;
  touch-action: pan-x;
  cursor: grab;
  user-select: none
}

.bench.dragging {
  cursor: grabbing
}

/* 비활성 후보 버튼 위에서도 컨테이너가 마우스 드래그를 받을 수 있게 한다. */
.bench .benchSlot:disabled {
  pointer-events: none
}

.bench::-webkit-scrollbar {
  display: none
}

.slot.benchSlot {
  position: static;
  flex: 0 0 40px;
  width: 40px;
  height: 40px;
  transform: none;
  font-size: 15px
}

.slot {
  position: absolute;
  transform: translate(-50%, -50%);
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: rgba(255, 255, 255, .14);
  border: 2px solid rgba(255, 255, 255, .25);
  color: #fff;
  font-size: 16px;
  font-weight: 800;
  cursor: pointer;
  display: grid;
  place-items: center;
  padding: 0
}

.selectBar.locked {
  opacity: .58;
  cursor: not-allowed
}

.slot:disabled {
  cursor: not-allowed;
  opacity: .78
}

.bench.locked {
  opacity: .55
}

.player:disabled {
  cursor: not-allowed;
  opacity: .42
}

.miniBox.locked {
  cursor: not-allowed
}

.slot:hover {
  background: rgba(255, 255, 255, .22)
}

.slot.filled {
  background: rgba(111, 159, 186, .22);
  border-color: #5fb8c9
}

.slot.active {
  outline: 2px solid #f0b429;
  outline-offset: 2px
}

.slot.gk {
  background: rgba(255, 255, 255, .2)
}

.slot.gk.filled {
  background: rgba(180, 190, 200, .4);
  border-color: #c9d2db
}

.slot.fw.filled {
  background: rgba(95, 184, 201, .3);
  border-color: #5fb8c9
}

.slot.mf.filled {
  background: rgba(217, 134, 113, .3);
  border-color: #d98671
}

.slot.df.filled {
  background: rgba(147, 181, 106, .3);
  border-color: #93b56a
}

.fieldChoice h2 {
  margin: 0 0 8px;
  font-size: 13px;
  text-align: center;
  color: rgba(255, 255, 255, .8);
  font-weight: 800
}

/* 잔디선택 / 선수교체 */
.toolPanel {
  position: relative
}

.toolGrid {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px
}

.toolBtn.on {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .12)
}

.grassPop {
  position: absolute;
  z-index: 30;
  left: 12px;
  right: 12px;
  bottom: calc(100% + 8px);
  padding: 10px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .16);
  background: #2a2b2e;
  box-shadow: 0 14px 40px rgba(0, 0, 0, .6);
  display: flex;
  flex-direction: column;
  gap: 9px
}

.popRow {
  display: flex;
  flex-direction: column;
  gap: 5px
}

.popLabel {
  font-size: 10px;
  font-weight: 800;
  color: rgba(255, 255, 255, .5)
}

.popOpts {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 5px
}

.popBtn {
  height: 24px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .14);
  background: rgba(255, 255, 255, .05);
  color: #ddd;
  font-size: 10px;
  font-weight: 700;
  cursor: pointer;
  padding: 0
}

.popBtn.on {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .2);
  color: #f0b429
}

.popBtn:disabled {
  opacity: .35;
  cursor: not-allowed
}

.popPreview {
  height: 34px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .18)
}

.popOk {
  height: 26px;
  border-radius: 4px;
  border: none;
  background: #f0b429;
  color: #191919;
  font-weight: 800;
  font-size: 11px;
  cursor: pointer
}

/* 잔디 팝업 — 터치 기준 크기 */
.grassPop { gap: 12px; padding: 14px }
.grassPop .popRow { gap: 7px }
.grassPop .popLabel { font-size: 12px; font-weight: 700; color: rgba(255, 255, 255, .55) }
.grassPop .popOpts { gap: 3px; padding: 3px; border-radius: 9px; background: rgba(255, 255, 255, .06) }
.grassPop .popBtn { height: 40px; border: none; border-radius: 7px; background: transparent; color: rgba(255, 255, 255, .75); font-size: 13px }
.grassPop .popBtn.on { background: rgba(240, 180, 41, .18); box-shadow: inset 0 0 0 1px rgba(240, 180, 41, .5); color: #f5c24a }
.grassPop .popBtn:active:not(:disabled) { background: rgba(255, 255, 255, .1) }
.grassPop .popPreview { height: 36px; border-radius: 7px }
.grassSource { margin: 0; color: rgba(255, 255, 255, .7); font-size: 13px; font-weight: 700 }
.grassErr { margin: 0; color: #ff8a8a; font-size: 12px }
.popActions { display: flex; gap: 8px }
.popActions .popOk { flex: 1; height: 40px; border-radius: 8px; font-size: 14px }
.popReset { flex: 1; height: 40px; border-radius: 8px; border: 1px solid rgba(255, 255, 255, .18); background: transparent; color: rgba(255, 255, 255, .8); font-size: 13px; font-weight: 700; cursor: pointer }
.popReset:active:not(:disabled) { background: rgba(255, 255, 255, .1) }
.popReset:disabled { opacity: .4; cursor: default }

.toolBtn {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 10px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .12);
  background: rgba(255, 255, 255, .04);
  color: rgba(255, 255, 255, .85);
  cursor: pointer
}

.toolBtn:hover {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .12)
}

.toolBtn:disabled {
  cursor: not-allowed;
  opacity: .42;
  filter: grayscale(.85)
}

.toolBtn:active {
  transform: scale(.98)
}

.toolIcon {
  width: 52px;
  height: 44px;
  border-radius: 4px;
  display: grid;
  place-items: center;
  font-size: 24px;
  color: #eee
}

.grassIcon {
  background: repeating-linear-gradient(90deg, #2f7d3c 0 8px, #256a31 8px 16px);
  border: 1px solid rgba(255, 255, 255, .25)
}

.subIcon {
  background: rgba(255, 255, 255, .08);
  border: 1px solid rgba(255, 255, 255, .2);
  color: #f0b429
}

.toolLabel {
  font-size: 13px;
  font-weight: 800;
  letter-spacing: .02em
}

.miniPitch {
  flex: 1;
  min-height: 0;
  position: relative;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(0, 0, 0, .14);
  overflow: hidden
}

.miniHalf {
  position: absolute;
  left: 50%;
  top: 0;
  bottom: 0;
  border-left: 1px solid rgba(255, 255, 255, .25);
  z-index: 1;
  pointer-events: none
}

.miniCircle {
  position: absolute;
  width: 34%;
  aspect-ratio: 1;
  max-width: 60px;
  border: 1px solid rgba(255, 255, 255, .25);
  border-radius: 50%;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  z-index: 1;
  pointer-events: none
}

.miniPenalty {
  position: absolute;
  top: 18%;
  bottom: 18%;
  width: 14%;
  border: 1px solid rgba(255, 255, 255, .25);
  z-index: 1;
  pointer-events: none
}

.miniPenalty.left {
  left: 0;
  border-left: none
}

.miniPenalty.right {
  right: 0;
  border-right: none
}

.miniGoal {
  position: absolute;
  top: 38%;
  bottom: 38%;
  width: 4%;
  border: 1px solid rgba(255, 255, 255, .25);
  z-index: 1;
  pointer-events: none
}

.miniGoal.left {
  left: 0;
  border-left: none
}

.miniGoal.right {
  right: 0;
  border-right: none
}

.miniBox {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 50%;
  cursor: pointer
}

.miniBox:not(.locked):active {
  background: rgba(255, 255, 255, .1)
}

.miniBox.active {
  background: rgba(111, 159, 186, .45)
}

.leftBox {
  left: 0
}

.rightBox {
  right: 0
}

.playerRegistrationLink {
  display: block;
  margin-top: 8px;
  padding: 7px 10px;
  border: 1px solid #41516a;
  border-radius: 5px;
  color: #91dbea;
  font-size: 13px;
  text-align: center;
  text-decoration: none;
}
.playerRegistrationLink:hover {
  background: rgba(145, 219, 234, .08);
  border-color: #91dbea;
}
.playerPanel {}

.tabs {
  height: 30px;
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 6px
}

.tabs button {
  padding: 0;
  font: inherit;
  display: grid;
  place-items: center;
  background: #f2f2f2;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  color: #222;
  font-size: 10px;
  font-weight: 800;
  cursor: pointer
}

.tabs .off {
  background: rgba(255, 255, 255, .04);
  border-color: rgba(255, 255, 255, .1);
  color: rgba(255, 255, 255, .5)
}

.tabs .off:hover {
  background: rgba(255, 255, 255, .1);
  color: rgba(255, 255, 255, .8)
}

.playerGrid {
  flex: 1;
  margin-top: 8px;
  display: grid;
  grid-template-columns: repeat(7, 1fr);
  gap: 1px;
  background: rgba(255, 255, 255, .06);
  border-radius: 4px;
  overflow: hidden
}

.player {
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  border: 1px solid rgba(255, 255, 255, .04);
  background: rgba(255, 255, 255, .03);
  overflow: hidden;
  padding: 0;
  cursor: default
}

.player.pickable {
  cursor: grab
}

.player.pickable:active {
  cursor: grabbing
}

.player.pickable:hover {
  background: rgba(255, 255, 255, .08);
  border-color: rgba(255, 255, 255, .15)
}

.player.used {
  opacity: .3;
  cursor: not-allowed
}

.player strong {
  font-size: 23px;
  line-height: 25px;
  color: rgba(255, 255, 255, .85)
}

.player span {
  max-width: 100%;
  padding: 0 2px;
  overflow: hidden;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  line-height: 13px;
  text-align: center;
  word-break: break-all;
  color: rgba(255, 255, 255, .45);
  font-size: 11px
}

.player.gk strong {
  color: rgba(255, 255, 255, .55)
}

.player.fw strong {
  color: #5fb8c9
}

.player.mf strong {
  color: #d98671
}

.player.df strong {
  color: #93b56a
}

.player.empty {
  min-height: 20px
}

/* 선수 교체 — 세로 공간을 더 쓰도록 아래 행(진영선택·도구·시작)까지 덮어 늘린다.
   아래 행을 다 덮지는 않고 170px 만 아래로 확장. */
.playerPanel.subMode {
  position: absolute;
  top: 0;
  right: 0;
  z-index: 5;
  width: calc(50% - 5px);
  height: calc(100% + 170px);
  background: #151a24;
  border-color: rgba(255, 255, 255, .14);
  box-shadow: 0 10px 30px rgba(0, 0, 0, .45)
}

.subTabs {
  height: 38px;
  grid-template-columns: 1fr 32px;
  align-items: center;
  padding-bottom: 6px;
  border-bottom: 1px solid rgba(255, 255, 255, .08)
}

.tabs .subClose {
  height: 32px;
  border-color: rgba(255, 255, 255, .18);
  background: transparent;
  color: rgba(255, 255, 255, .75);
  font-size: 16px;
  line-height: 1
}

.tabs .subClose:active {
  background: rgba(255, 255, 255, .14);
  color: #fff
}

/* 제목은 버튼처럼 보이지 않게 — 좌측 정렬 텍스트 + 아래 구분선 */
.subTitle {
  margin: 0;
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 14px;
  font-weight: 800;
  color: rgba(255, 255, 255, .9)
}

.subTitleIcon {
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 5px;
  background: rgba(240, 180, 41, .16);
  color: #f0b429;
  font-size: 12px
}

.subTimeRow {
  height: 38px;
  margin-top: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: rgba(255, 255, 255, .55);
  font-size: 12px
}

.subTimeRow strong {
  min-width: 28px;
  text-align: center;
  color: #f0b429;
  font: 700 18px ui-monospace, monospace
}

.subTimeRow b {
  color: #f0b429
}

.subTimeBtn {
  width: 32px;
  height: 32px;
  font-size: 16px;
  padding: 0;
  border: 1px solid rgba(255, 255, 255, .18);
  border-radius: 4px;
  background: rgba(255, 255, 255, .05);
  color: #ddd;
  cursor: pointer
}

.subCols {
  flex: 1.6;
  min-height: 0;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  padding: 8px 0
}

.subItem {
  cursor: grab
}

.subItem:active {
  cursor: grabbing
}

.subItem.dragging {
  opacity: .4
}

.subCol {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 6px
}

.subColHead {
  height: 28px;
  display: grid;
  place-items: center;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 800;
  letter-spacing: .02em
}

.subColHead.out {
  background: rgba(217, 134, 113, .18);
  color: #d98671;
  border: 1px solid rgba(217, 134, 113, .4)
}

.subColHead.in {
  background: rgba(147, 181, 106, .18);
  color: #93b56a;
  border: 1px solid rgba(147, 181, 106, .4)
}

/* 카드는 DidInput.vue 의 교체 카드와 같은 느낌으로 — 폭이 좁아 2줄까지만 조금 더 크게 */
.subList {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: 1fr 1fr;
  grid-auto-rows: 46px;
  gap: 6px;
  align-content: start;
  padding-right: 0;
  /* 교체 목록이 커져 자리가 줄면 마지막 줄이 잘리지 않고 스크롤되게 */
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: rgba(255, 255, 255, .2) transparent
}

.subItem {
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .12);
  background: rgba(255, 255, 255, .04);
  cursor: pointer;
  padding: 0 4px
}

.subItem strong {
  font-size: 18px;
  font-weight: 900;
  line-height: 1
}

/* 경고/퇴장 표시 — 흐름 밖(absolute)에 두어 번호·이름 위치가 카드 없는 선수와 동일하게 유지 */
.subItem {
  position: relative
}

.subItem .cardMark {
  position: absolute;
  top: 5px;
  right: 6px;
  width: 8px;
  height: 11px;
  border-radius: 1px;
  pointer-events: none
}

.cardMark.y {
  background: #f5c518
}

.cardMark.r {
  background: #e5484d
}

.subItem span {
  font-size: 10px;
  color: rgba(255, 255, 255, .6);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%
}

.subItem.gk strong {
  color: #ddd
}

.subItem.fw strong {
  color: #5fb8c9
}

.subItem.mf strong {
  color: #d98671
}

.subItem.df strong {
  color: #93b56a
}

/* 태블릿은 탭 후 :hover 가 남아 선택(.on)처럼 보이므로 hover 대신 누르는 동안만 반응한다 */
.subItem:active:not(.on) {
  background: rgba(255, 255, 255, .1)
}

.subItem.on {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .24);
  box-shadow: 0 0 0 1px #f0b429 inset
}

.subItem.done {
  opacity: .4;
  cursor: not-allowed
}

/* In/Out 태그 — 흐름 밖(absolute) 왼쪽 상단에 두어 번호·이름 위치는 다른 선수와 동일하게 유지.
   오른쪽 상단은 경고/퇴장 표시(.cardMark) 자리. 눈에 띄지 않게 DidInput 의 교체됨 태그처럼 회색으로. */
.subItem .subTag {
  position: absolute;
  top: 3px;
  left: 3px;
  max-width: none;
  font-size: 8px;
  color: rgba(255, 255, 255, .45);
  border: 1px solid rgba(255, 255, 255, .18);
  border-radius: 3px;
  padding: 0 3px;
  line-height: 1.4
}

.subEmpty {
  grid-column: 1/3;
  color: rgba(255, 255, 255, .35);
  font-size: 12px;
  text-align: center;
  padding-top: 14px
}

/* 교체 이력 — DidInput.vue 의 subHistory 와 같은 형식(칸 폭만 이 패널 너비에 맞춤) */
.subHistory {
  flex: 0 0 auto;
  max-height: 210px;
  display: flex;
  flex-direction: column;
  border: 1px solid rgba(255, 255, 255, .08);
  border-radius: 6px;
  overflow: hidden;
  margin-bottom: 8px
}

.subHistBody {
  flex: 1;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-color: rgba(255, 255, 255, .2) transparent
}

.subHistHead,
.subHistRow {
  display: grid;
  grid-template-columns: 56px 48px 1fr 1fr 44px;
  align-items: center;
  gap: 6px;
  padding: 9px 8px;
  font-size: 13px
}

.subHistHead {
  background: #1b2130;
  color: rgba(255, 255, 255, .45);
  font-weight: 600
}

.subHistRow {
  border-top: 1px solid rgba(255, 255, 255, .06);
  color: rgba(255, 255, 255, .8)
}

.subHistRow.pending {
  background: rgba(240, 180, 41, .08);
  border-left: 2px solid #f0b429
}

.subHistRow .hP {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis
}

.subHistRow .outP {
  color: #f87171
}

.subHistRow .inP {
  color: #4ade80
}

/* 등번호는 이름과 붙어 보이지 않게 고정폭·굵게 구분한다 — DidInput.vue 교체 히스토리와 동일 */
.histNo {
  display: inline-block;
  width: 2.4ch;
  margin-right: 6px;
  font-family: ui-monospace, monospace;
  font-weight: 700;
  text-align: left
}

.subHistRow .hAct {
  display: flex;
  gap: 4px;
  justify-content: flex-end
}

.subHistEmpty {
  padding: 8px;
  text-align: center;
  color: rgba(255, 255, 255, .35);
  font-size: 12px
}

.subUndo {
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .05);
  color: rgba(255, 255, 255, .6);
  font-size: 11px;
  border-radius: 4px;
  padding: 4px 7px;
  cursor: pointer
}

.subUndo:active {
  color: #fff;
  border-color: rgba(239, 68, 68, .5)
}

.subActions {
  height: 40px;
  display: grid;
  grid-template-columns: 1fr 1fr 1fr;
  gap: 8px
}

.subActions.twoActions {
  grid-template-columns: 1fr 1fr;
}

.subCancel,
.subQueue,
.subSave {
  border-radius: 6px;
  font-size: 14px;
  font-weight: 800;
  cursor: pointer;
  border: 1px solid #f0b429;
  background: transparent;
  color: #f0b429
}

.subCancel:active {
  background: rgba(240, 180, 41, .14)
}

.subQueue:active:not(:disabled) {
  background: rgba(240, 180, 41, .14)
}

.subQueue:disabled {
  border-color: rgba(255, 255, 255, .18);
  color: rgba(255, 255, 255, .35);
  cursor: not-allowed
}

.subSave {
  background: #f0b429;
  color: #191919
}

.subSave:disabled {
  background: transparent;
  border-color: rgba(255, 255, 255, .18);
  color: rgba(255, 255, 255, .35);
  cursor: not-allowed
}

.legend {
  height: 19px;
  display: flex;
  align-items: end;
  justify-content: flex-end;
  gap: 7px;
  font-size: 9px
}

.legend span {
  padding: 1px 8px;
  border-radius: 3px;
  color: white;
  font-weight: 700
}

.legend .gk {
  background: rgba(255, 255, 255, .25)
}

.legend .fw {
  background: #5fb8c9
}

.legend .mf {
  background: #d98671
}

.legend .df {
  background: #93b56a
}


.modeToggle {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  margin-bottom: 8px
}

.modeBtn {
  height: 22px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .12);
  background: rgba(255, 255, 255, .03);
  color: rgba(255, 255, 255, .45);
  font-size: 10px;
  font-weight: 800;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px
}

.modeBtn small {
  position: absolute;
  right: 8px;
  bottom: 3px;
  font-size: 8px;
  font-weight: 600;
  color: rgba(255, 255, 255, .3)
}

.modeBtn.on {
  background: rgba(240, 180, 41, .18);
  border-color: #f0b429;
  color: #f0b429
}

.modeBtn.on small {
  color: rgba(240, 180, 41, .65)
}

.startPanel p {
  margin: 0 0 10px;
  text-align: center;
  font-size: 11px;
  line-height: 1.4;
  color: rgba(255, 255, 255, .75)
}

.startPanel p b {
  color: rgba(241, 180, 0, .95)
}

.startBtn {
  height: 43px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .1);
  background: rgba(255, 255, 255, .04);
  color: rgba(255, 255, 255, .35);
  cursor: not-allowed
}

.startBtn:not(:disabled) {
  background: #f0b429;
  border-color: #f0b429;
  color: #161200;
  font-weight: 800;
  cursor: pointer
}

.startPanel .matchIdTag {
  position: absolute;
  left: 8px;
  bottom: 3px;
  color: rgba(255, 255, 255, .25);
  font-size: 8px
}

.halfActions {
  display: grid;
  grid-template-columns: 1fr 1.4fr;
  gap: 8px
}

/* 경기 정보 변경 옆 한 칸 안에 전반 수정(위) / 후반 수정(아래)을 세로로 쌓는다. */
.halfEditPair {
  display: grid;
  grid-template-columns: 1fr;
  gap: 8px
}

/* 옆 칸이 두 줄(전반/후반 수정)이어도 경기 정보 변경은 늘어나지 않고 세로 가운데에 둔다. */
.halfActions > .editBtn {
  align-self: center
}

/* 패널이 좁아도 버튼 글자가 칸 밖으로 넘치지 않게: 칸은 글자 폭보다 줄어들 수 있고,
   글자는 단어 단위로 줄바꿈하며 높이는 최소 43px 에서 필요한 만큼 늘어난다. */
.halfActions .editBtn,
.halfActions .startBtn {
  min-width: 0;
  height: auto;
  min-height: 43px;
  padding: 6px 8px;
  line-height: 1.25;
  white-space: normal;
  word-break: keep-all;
  overflow-wrap: anywhere
}

.halfActions > *,
.halfEditPair > * {
  min-width: 0
}

/* 전반/후반 수정이 있는 줄은 2×2 로 둔다.
     [경기 정보 변경][후반 수정]
     [전반 수정    ][최종 갱신]
   halfEditPair 는 display: contents 로 풀어 두 수정 버튼을 바깥 그리드 칸에 직접 놓는다. */
.halfActions.pairRow {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  align-items: stretch
}

.halfActions.pairRow > .halfEditPair {
  display: contents
}

.halfActions.pairRow > .editBtn {
  align-self: stretch
}

.halfActions.pairRow .halfEditPair > .editBtn,
.halfActions.pairRow > .editBtn,
.halfActions.pairRow > .startBtn {
  min-height: 40px
}

/* 네 버튼이 모두 있을 때만 후반 수정을 윗줄, 전반 수정을 아랫줄로 바꿔 놓는다. */
.halfActions.pairRow:has(> .editBtn):has(> .startBtn) .halfEditPair > :last-child {
  order: 1
}

.halfActions.pairRow:has(> .editBtn):has(> .startBtn) .halfEditPair > :first-child {
  order: 2
}

.halfActions.pairRow:has(> .editBtn):has(> .startBtn) > .startBtn {
  order: 3
}

/* 최종 갱신이 없으면 경기 정보 변경이 윗줄 전체, 아랫줄에 전반 | 후반 수정. */
.halfActions.pairRow > .editBtn:nth-last-child(2) {
  grid-column: 1 / -1;
  align-self: stretch
}

/* 수정 버튼만 있으면(매니저 등) 전처럼 전체 폭으로 위아래에 쌓는다. */
.halfActions.pairRow > .halfEditPair:only-child {
  display: grid;
  grid-column: 1 / -1
}

/* 경기 정보 변경 권한이 없으면 윗줄 전반 | 후반 수정, 아랫줄 최종 갱신 전체. */
.halfActions.pairRow > .halfEditPair:first-child ~ .startBtn {
  grid-column: 1 / -1
}

/* 내용이 패널보다 높아져도 위쪽 안내 문구가 잘리지 않게 한다. */
.startPanel {
  justify-content: safe center;
  overflow-y: auto
}

/* 수정 화면 진입 중인 버튼: 비활성이어도 흐려지지 않고 노란 테두리 + 회전 표시. */
.halfEditPair > .editBtn.entering:disabled {
  opacity: 1;
  border-color: #f0b429;
  color: #f0b429;
  cursor: progress
}

.enterSpinner {
  display: inline-block;
  width: 14px;
  height: 14px;
  margin-right: 8px;
  vertical-align: -2px;
  border: 2px solid rgba(240, 180, 41, .3);
  border-top-color: #f0b429;
  border-radius: 50%;
  animation: enterSpin .7s linear infinite
}

@keyframes enterSpin {
  to { transform: rotate(360deg) }
}

.halfActions > .halfEditPair:only-child {
  grid-column: 1 / -1
}

.halfActions3 {
  grid-template-columns: 1fr 1fr 1.3fr
}

.editBtn {
  height: 43px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .16);
  background: rgba(255, 255, 255, .04);
  color: #ddd;
  font-weight: 800;
  cursor: pointer
}

.editBtn:hover {
  background: rgba(255, 255, 255, .1)
}

.editBtn:disabled {
  opacity: .35;
  cursor: not-allowed
}

.halfActions .startBtn {
  background: #f0b429;
  border-color: #f0b429;
  color: #161200;
  cursor: pointer
}

/* 버튼이 3개라 아랫줄로 내려간 시작 버튼은 윗줄 두 버튼 폭에 맞춰 가로로 꽉 채운다. */
.halfActions:not(.pairRow) > .startBtn:nth-child(3) {
  grid-column: 1 / -1
}

/* 경기 정보 변경 중에는 취소를 왼쪽, 변경 완료를 오른쪽(넓은 칸)에 둔다. */
.halfActions > .cancelEditBtn {
  order: -1
}

/* 세팅 저장 전·경기 정보 변경 중에는 버튼이 하나뿐이라 한 줄을 꽉 채운다. */
.halfActions > :only-child {
  grid-column: 1 / -1
}

.refreshBtn {
  height: 43px;
  border-radius: 4px;
  border: 1px solid rgba(240, 180, 41, .4);
  background: rgba(240, 180, 41, .08);
  color: #f0b429;
  font-weight: 800;
  cursor: pointer;
  font-size: 12px
}

.refreshBtn:hover:not(:disabled) {
  background: rgba(240, 180, 41, .18)
}

.refreshBtn:disabled {
  opacity: .35;
  cursor: not-allowed;
  color: rgba(255, 255, 255, .35);
  border-color: rgba(255, 255, 255, .16);
  background: transparent
}

.lockNotice {
  margin: 0 0 8px;
  font-size: 11px;
  color: #f0b429;
  text-align: center
}

.draftNotice {
  margin: 0 0 8px;
  font-size: 11px;
  color: #f0b429;
  text-align: center
}

.lifecycleError {
  margin: 8px 0 0;
  font-size: 11px;
  color: #ff8b8b;
  text-align: center;
  line-height: 1.4
}

.analystInfo {
  margin-top: 6px;
  height: 26px;
  border-radius: 4px;
  display: grid;
  place-items: center;
  font-size: 10px;
  font-weight: 800;
  letter-spacing: .03em
}

.analystLevel {
  border: 1px dashed rgba(240, 180, 41, .5);
  background: rgba(240, 180, 41, .08);
  color: #f0b429;
}
.analystLevel.basic {
  background: rgba(99, 192, 162, .12);
  border-color: rgba(99, 192, 162, .5);
  color: #63c0a2
}
.analystRole {
  border: 1px dashed rgba(82, 184, 217, .55);
  background: rgba(82, 184, 217, .08);
  color: #71d5ee;
}
.analystRole.assistant {
  border-color: rgba(185, 122, 232, .55);
  background: rgba(185, 122, 232, .08);
  color: #d4a4f4;
}
</style>
