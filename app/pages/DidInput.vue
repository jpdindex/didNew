<script setup lang="ts">
import { Timestamp, deleteField, doc, getDoc, updateDoc } from 'firebase/firestore'
import {
  applyResult,
  canBeOwnGoal,
  closePrecedingOpenAct,
  computeAttackPaths,
  createActRecord,
  createResultRecord,
  isPkRecord,
  pkSpotNear,
  type ActCode,
  type DidRecord,
  type ResCode,
} from '~/utils/didLogic'
import { useInputPreview } from '~/composables/useInputPreview'
import {
  GRASS_LINE_OPTIONS,
  GRASS_PATTERNS,
  grassBackground,
  grassLabel,
  matchGrassOverride,
  stadiumGrass,
  stadiumGrassCode,
  type GrassLines,
  type GrassPattern,
} from '~/utils/grass'
import {
  GOAL_TARGET,
  goalFramePoint,
  goalOuterPoint,
  goalPointToScreenFraction,
  isWithinGoalOneMeter,
  type GoalZoneResult,
} from '~/utils/goalCoordinates'
import { canPickForCard, groupCardsByPlayer, isSentOff, secondYellowCards, type CardRecord } from '~/utils/card'
import type { HalfStatus, MatchSquadPlayer, SubRecord } from '~/composables/useMatchState'
import type { DraftResponse } from '~/composables/useMatchCollaboration'
import { FORMATIONS, GK_SLOT, assignmentsFromLineup, formationPickAreas } from '~/utils/formationLayout'
import { formatMatchClock, formatMatchMinute } from '~/utils/matchClock'

const route = useRoute()
const home = computed(() => String(route.query.home ?? route.query.homeName ?? 'Vallecano').trim() || 'Vallecano')
const away = computed(() => String(route.query.away ?? route.query.awayName ?? route.query.opponent ?? 'Real Madrid').trim() || 'Real Madrid')
const gi_part = computed(() => ((game.value.side ?? route.query.side) === 'right' ? 'R' : 'L')) // 저장된 전반 진영을 우선 사용
const inputMode = computed(() => (route.query.mode === '실시간' ? '실시간' : '분석')) // 실시간=정지불가, 분석(디폴트)=정지가능

// TeamSelection(대기 화면)과 공유하는 상태. 전반/후반 종료 시 여기에 저장하고
// TeamSelection 으로 돌아가며, "수정"/"후반전 시작"으로 다시 들어올 때 이어서 불러온다.
const game = useMatchState()
const { request } = useBackendApi()
const { preview: previewInput, schedule: scheduleInputPreview } = useInputPreview()
const { saveLocal, save: saveDraft, finalizeAdvanced, recover: recoverDraft, hydrate: hydrateDraft } = useMatchDraft()
const { join: joinCollaboration, enter: enterCollaboration, start: startCollaboration, stop: stopCollaboration, syncState, syncRecords, syncStateRecords, syncCards, syncSetup, removeRecord, mergeRemoteRecords, markLocalRecords, markLocalCards, roomStatus, acceptServer, keepLocal } = useMatchCollaboration()
const requestedRole = route.query.role === 'assistant' || route.query.role === 'manager' ? route.query.role : 'primary'
const isPrimary = computed(() => game.value.lifecycleControl)
const resumeHalf = route.query.resumeHalf === '후반' ? '후반' : route.query.resumeHalf === '전반' ? '전반' : null
// "수정"으로 들어온 경우(이미 끝난 half를 고치러 옴)와 실시간으로 기록 중인 경우를
// 구분한다. 수정 화면은 시계가 멈춰 있고, 우상단 버튼도 "{half} 종료"가 아니라
// 항상 "대기방으로 나가기"로 보여야 한다 — editHalf()/editPausedHalf() 가 이 쿼리를 붙여 보낸다.
const isEditMode = route.query.edit === '1'
// 최종 RAW를 다시 열어 고치는 경우에는 대기방 복귀가 아니라, 즉시 RAW를 교체하는
// "수정 완료" 흐름을 쓴다. 일반 전/후반 편집과 상태 전이를 섞지 않는다.
const isFinalCorrection = route.query.finalCorrection === '1'

type InputSetup = {
  formationKey: string
  fieldSide: 'left' | 'right' | null
  lineup: Array<Record<string, unknown>>
  lineupIsBaseline?: boolean
  subs: SubRecord[]
  inputMode: '분석' | '실시간'
}

function applyInputSetup(setup: InputSetup | null | undefined) {
  if (!setup || !FORMATIONS[setup.formationKey]) return false
  const assigned = assignmentsFromLineup(setup.formationKey, setup.lineup)
  if (!Object.keys(assigned).length) return false
  // Keep the selected players, rather than their mutable field/bench slots,
  // when a setup echo arrives while a substitution is being edited.
  const editIndex = editingSubIndex.value
  const editId = editIndex === null ? null : game.value.subs[editIndex]?.id
  const selectedOut = subOutSlot.value ? game.value.assigned[subOutSlot.value] : undefined
  const selectedIn = subInSlot.value ? game.value.assigned[subInSlot.value] : undefined
  game.value.formationKey = setup.formationKey
  if (setup.fieldSide === 'left' || setup.fieldSide === 'right') game.value.side = setup.fieldSide
  if (setup.lineupIsBaseline) {
    for (const sub of [...setup.subs].sort((a, b) => HALF_ORDER[a.half] * 100000 + a.seconds - (HALF_ORDER[b.half] * 100000 + b.seconds))) {
      const outSlot = Object.entries(assigned).find(([, playerId]) => playerId === sub.outPlayer)?.[0]
      const inSlot = Object.entries(assigned).find(([, playerId]) => playerId === sub.inPlayer)?.[0]
      if (outSlot && inSlot && !outSlot.startsWith('b') && inSlot.startsWith('b')) {
        [assigned[outSlot], assigned[inSlot]] = [assigned[inSlot], assigned[outSlot]]
      }
    }
  }
  if (editId) {
    const nextIndex = setup.subs.findIndex(sub => sub.id === editId)
    if (nextIndex >= 0) {
      // The shared setup describes the current lineup. The editor needs the
      // lineup immediately before this substitution, including earlier subs.
      for (const sub of setup.subs.slice(nextIndex).reverse()) {
        const outSlot = Object.entries(assigned).find(([, id]) => id === sub.outPlayer)?.[0]
        const inSlot = Object.entries(assigned).find(([, id]) => id === sub.inPlayer)?.[0]
        if (outSlot && inSlot) [assigned[outSlot], assigned[inSlot]] = [assigned[inSlot], assigned[outSlot]]
      }
      editingSubIndex.value = nextIndex
      subOutSlot.value = Object.entries(assigned).find(([, id]) => id === selectedOut)?.[0] ?? null
      subInSlot.value = Object.entries(assigned).find(([, id]) => id === selectedIn)?.[0] ?? null
    } else {
      editingSubIndex.value = null
      subOutSlot.value = null
      subInSlot.value = null
    }
  } else {
    // An earlier substitution ACK may arrive while the next pair is selected.
    // Rebind those selections by player; never apply the unsubmitted pair.
    subOutSlot.value = selectedOut ? Object.entries(assigned).find(([, id]) => id === selectedOut)?.[0] ?? null : null
    subInSlot.value = selectedIn ? Object.entries(assigned).find(([, id]) => id === selectedIn)?.[0] ?? null : null
  }
  game.value.assigned = assigned
  game.value.subs = setup.subs.map(sub => ({ ...sub }))
  game.value.inputMode = setup.inputMode
  return true
}
let appliedSetupRevision = -1
// 수정 화면에서 "대기방으로 나가기"를 누르면 돌아갈 상태. 끝난 half 를 고치러 왔으면
// 'H1_done'/'H2_done' 이 들어있어 후반전 시작 화면으로, 정지 중이던 half 를 고치러
// 왔으면 'H1'/'H2' 가 들어있어 그 정지 화면으로 정확히 되돌아간다. 없으면(수정이 아닌
// 일반 정지) half 기준으로 진행중 상태를 그대로 유지한다.
const editReturnStatus = route.query.editReturn as HalfStatus | undefined

const homeScore = ref(game.value.homeScore)
const awayScore = ref(game.value.awayScore)
const half = ref<'전반' | '후반'>(resumeHalf ?? '전반')
// 레코드에 태그로 남기는 half 코드. didLogic.ts/schema.ts 와 맞춘다.
const halfCode = computed<'H1' | 'H2'>(() => (half.value === '전반' ? 'H1' : 'H2'))
// 경과초는 공유 상태에서 이어받는다. "대기방으로 나가기"로 빠져나갔다가 다시 들어오면
// 그 시간부터 이어서 흐른다. 새 half 를 시작할 때는 TeamSelection 이 0 으로 초기화한다.
// 수정 화면(isEditMode)에서는 지금 보고 있는 half 자체의 확정 시간(h1Seconds/h2Seconds)에서
// 시작한다 — game.seconds 하나로는 마지막에 종료한 half 값만 남기 때문이다.
const seconds = ref(
  isEditMode
    ? (half.value === '전반' ? game.value.h1Seconds : game.value.h2Seconds)
    : game.value.seconds
)
// 수정 화면에서는 시간이 멈춰 있어야 한다 — 끝난(또는 나가기 직전 멈춘) 시각 그대로 고정.
const paused = ref(isEditMode)
const halfFinishBusy = ref(false)
const clock = computed(() => formatMatchClock(seconds.value, halfCode.value))
function commitClockState(status = game.value.halfStatus) {
  const currentSeconds = Math.max(0, seconds.value)
  seconds.value = currentSeconds
  game.value.seconds = currentSeconds
  if (half.value === '전반') game.value.h1Seconds = currentSeconds
  else game.value.h2Seconds = currentSeconds
  game.value.halfStatus = status
  game.value.clockStartedAt = paused.value ? null : tickStartedAt - tickBaseSeconds * 1000
}
// 시계 양옆 화살표로 시간을 수동 보정한다. ◀ 는 1초 줄이고 ▶ 는 1초 늘린다(0초 아래로는 안 내려간다).
function stepSeconds(delta: number) {
  // 기록 수정 중이면 경기 시계 대신 그 기록의 시간(아래 수정 바의 초)을 움직인다.
  if (editingId.value) {
    stepEditSecond(delta)
    return
  }
  // 수정 화면에서 기록을 눌러 기준 시각을 잡아둔 상태면, 그 기준 시각(새로 끼워 넣을 기록의
  // 시간)을 움직인다. 확정된 half 종료 시각(seconds)은 건드리지 않는다.
  if ((isEditMode || historyPinned.value) && anchorSeconds.value !== null) {
    anchorSeconds.value = Math.max(0, anchorSeconds.value + delta)
    if (pendingSeconds.value !== null) pendingSeconds.value = anchorSeconds.value
    return
  }
  if (!isPrimary.value) return
  seconds.value = Math.max(0, seconds.value + delta)
  // 실행 중인 타이머가 다음 tick에서 이전 기준값으로 되돌리지 않도록
  // 수동 보정값을 새 기준 시각으로 즉시 반영한다.
  if (timer && !paused.value) {
    tickBaseSeconds = seconds.value
    tickStartedAt = Date.now()
  }
  // 수동 시계 보정도 일시정지와 같은 공유 경기 상태다. 실행 중에는
  // 보정된 초를 기준으로 시작 시각을 다시 만들고, 정지 중에는 초 자체를
  // 확정값으로 보낸다. 그래야 보조 분석관도 앞으로/뒤로 정확히 따른다.
  commitClockState()
  void syncState(game.value).catch(() => false)
}

// 시계 −/+ 버튼: 짧게 누르면 1초, 길게 누르고 있으면 30초씩 반복해서 움직인다(터치펜 기준).
// click 대신 pointer 이벤트로 처리해서, 길게 누른 뒤 손을 뗐을 때 1초가 한 번 더 붙지 않게 한다.
const HOLD_DELAY_MS = 500
const HOLD_REPEAT_MS = 350
const HOLD_STEP_SECONDS = 30
let holdTimer: ReturnType<typeof setTimeout> | undefined
let holdDir = 0
let holdRepeated = false
function stopTimeHold() {
  if (holdTimer) clearTimeout(holdTimer)
  holdTimer = undefined
  holdDir = 0
}
function startTimeHold(dir: number, e: PointerEvent) {
  stopTimeHold()
  ;(e.currentTarget as HTMLElement | null)?.setPointerCapture?.(e.pointerId)
  holdDir = dir
  holdRepeated = false
  const repeat = () => {
    holdRepeated = true
    stepSeconds(holdDir * HOLD_STEP_SECONDS)
    holdTimer = setTimeout(repeat, HOLD_REPEAT_MS)
  }
  holdTimer = setTimeout(repeat, HOLD_DELAY_MS)
}
function endTimeHold() {
  const dir = holdDir
  const repeated = holdRepeated
  stopTimeHold()
  if (dir && !repeated) stepSeconds(dir)
}
onUnmounted(stopTimeHold)

// 수정 화면 전용: 시계의 "전반"/"후반" 라벨을 눌러 편집 대상 half 를 바꾼다.
// 지금 보던 half 의 조정값을 먼저 저장해두고, 누른 half 의 저장된 시간을 불러온다.
function selectHalf(target: '전반' | '후반') {
  if (!isEditMode || target === half.value) return
  if (half.value === '전반') game.value.h1Seconds = seconds.value
  else game.value.h2Seconds = seconds.value
  half.value = target
  seconds.value = target === '전반' ? game.value.h1Seconds : game.value.h2Seconds
  anchorSeconds.value = null
}
let timer: ReturnType<typeof setInterval> | undefined
// onMounted awaits several requests. If the screen is left meanwhile, the rest
// of the entry (sync start, first writes) must not run against the shared game
// state that now belongs to the next screen or another match.
let disposed = false
let applyingRemoteDraft = false
let draftReady = false
let tickStartedAt = 0
let tickBaseSeconds = 0
function startTicking(sharedStartedAt?: number) {
  if (timer) clearInterval(timer)
  // setInterval 호출 횟수 대신 실제 시각을 기준으로 계산한다.
  // 브라우저가 백그라운드 탭의 타이머를 지연시켜도 초가 10초 단위로 튀지 않는다.
  const resumedAt = sharedStartedAt ?? game.value.clockStartedAt
  tickStartedAt = resumedAt ?? Date.now()
  tickBaseSeconds = resumedAt ? 0 : seconds.value
  // clockStartedAt is the authoritative wall-clock anchor. Do not retain a
  // larger local value here: a primary may have deliberately adjusted time
  // backwards and assistants must apply that correction too.
  if (resumedAt) seconds.value = Math.max(0, Math.floor((Date.now() - resumedAt) / 1000))
  game.value.clockStartedAt = sharedStartedAt ?? (tickStartedAt - tickBaseSeconds * 1000)
  game.value.seconds = seconds.value
  timer = setInterval(() => {
      const elapsed = Math.floor((Date.now() - tickStartedAt) / 1000)
    seconds.value = tickBaseSeconds + elapsed
    game.value.seconds = seconds.value
  }, 250)
}
onMounted(async () => {
  const matchId = String(route.query.matchId ?? '')
  // A direct URL entry or browser refresh creates the shared state with its
  // default "home" team. The route is the session identity, so apply it
  // before selecting the Draft/IndexedDB key.
  const requestedTeam = route.query.team === 'away' ? 'away' : 'home'

  // 이미 TeamSelection에서 만들어 둔 진행 중 상태가 있으면 절대 Draft로 덮어쓰지 않는다.
  // 새로고침/직접 URL 진입처럼 메모리 상태가 실제로 비어 있을 때만 복구를 시도한다.
  const hasActiveClientState = Boolean(
    matchId &&
    game.value.matchId === matchId &&
    game.value.team === requestedTeam &&
    (
      Object.keys(game.value.assigned).length ||
      game.value.squads.home.length ||
      game.value.squads.away.length ||
      game.value.records.length
    )
  )

  // The URL identity must win over useState's initial defaults on every
  // entry. In particular, an assistant refresh must never become primary
  // before the server confirms its existing participant role.
  // 기록표는 서버 응답을 받아 맨 아래로 내린 뒤에 한 번에 보여준다. 응답이 늦어도
  // 계속 비어 있지 않도록 3초 뒤에는 그때까지의 기록으로 보여준다.
  tableShowTimer = setTimeout(() => {
    if (tableShown.value) return
    if (tableEl.value) tableEl.value.scrollTop = tableEl.value.scrollHeight
    tableShown.value = true
  }, 3000)

  game.value.team = requestedTeam
  if (matchId) game.value.matchId = matchId
  game.value.participantRole = requestedRole
  game.value.lifecycleControl = false

  let enterSucceeded = false
  let initialDraft: DraftResponse | null = null
  let enteredDraft: DraftResponse | null = null
  let enteredSetup: InputSetup | null = null
  let serverSquads: { home: MatchSquadPlayer[]; away: MatchSquadPlayer[] } | null = null
  const preparedInput = usePreparedInput()
  const preparedEntry = preparedInput.value
  preparedInput.value = null
  const canUsePreparedEntry = Boolean(
    hasActiveClientState && preparedEntry?.gmId === matchId &&
    preparedEntry.side === (requestedTeam === 'away' ? 'A' : 'H') &&
    preparedEntry.participant.role === requestedRole && preparedEntry.draft.status === 'ok' &&
    (isEditMode
      ? isFinalCorrection && preparedEntry.finalCorrection && preparedEntry.participant.control
      : !preparedEntry.finalCorrection && preparedEntry.draft.payload.status === game.value.halfStatus)
  )
  if (matchId) {
    try {
      const entry = canUsePreparedEntry && preparedEntry
        ? preparedEntry
        : await enterCollaboration(game.value, requestedRole)
      game.value.participantRole = entry.participant.role ?? requestedRole
      if (entry.participant.level) game.value.recorderLevel = entry.participant.level
      game.value.lifecycleControl = entry.participant.control === true
      enterSucceeded = true
      serverSquads = { home: entry.squads.H, away: entry.squads.A }
      game.value.squads = serverSquads
      enteredSetup = requestedTeam === 'away' ? entry.inputSetup.A : entry.inputSetup.H
      if (entry.draft.status === 'ok') {
        initialDraft = entry.draft
        if (!hasActiveClientState) {
          hydrateDraft(game.value, entry.draft.payload, entry.draft.clientState)
          enteredDraft = entry.draft
        }
      }
    } catch {
      // Keep the existing per-route sequence as a recovery path while the new
      // combined entry endpoint is unavailable.
    }
    if (disposed) return
  }

  if (matchId && !enterSucceeded) {
    try {
      await joinCollaboration(game.value, requestedRole)
    } catch {
      // TeamSelection already prevents a new primary from entering an owned
      // session. Keep the URL role as a read-only fallback while offline.
    }
    if (disposed) return
  }

  let recoveredDraft = false
  if (matchId && !hasActiveClientState && !enteredDraft) {
    game.value.inputMode = inputMode.value
    recoveredDraft = await recoverDraft(game.value).catch(() => false)
    if (disposed) return
    // records is a screen-local ref for rendering/editing. A direct URL entry
    // restores game.records asynchronously, so mirror it after recovery.
    records.value = [...game.value.records]
  }

  if (matchId && !enterSucceeded) {
    try {
      const payload = await request<{
        H: MatchSquadPlayer[]
        A: MatchSquadPlayer[]
        inputSetup: { H: InputSetup | null; A: InputSetup | null }
      }>(
        `/api/v1/match-input/matches/${encodeURIComponent(matchId)}/squads`
      )
      serverSquads = { home: payload.H, away: payload.A }
      game.value.squads = serverSquads
      const setups = payload.inputSetup ?? { H: null, A: null }
      applyInputSetup(requestedTeam === 'away' ? setups.A : setups.H)
    } catch {
      // 개발·오프라인 입력은 기존 임시 명단으로도 화면을 열 수 있다.
    }
    if (disposed) return
  }
  if (enteredSetup) applyInputSetup(enteredSetup)
  if (enteredDraft) {
    recoveredDraft = true
    records.value = [...game.value.records]
  }
  // Draft recovery may contain an older roster. Keep its records/assignments,
  // while the selectable players and numbers use this fixture's fresh lookup.
  if (serverSquads) game.value.squads = serverSquads
  // A running clock is never restored from an old seconds snapshot. Rejoin it
  // from the durable start timestamp; only a paused clock uses saved seconds.
  if (!isEditMode && game.value.clockStartedAt) {
    seconds.value = Math.max(game.value.seconds, Math.floor((Date.now() - game.value.clockStartedAt) / 1000))
  } else {
    seconds.value = game.value.seconds
  }
  game.value.seconds = seconds.value
  // 공유 game 상태는 화면을 나가면 다음 경기가 쓴다. 이 화면의 경기·팀이 아닐 때 도착한
  // 응답은 절대 반영하지 않는다(다른 경기 기록이 새 경기 화면에 덮이던 문제).
  const isCurrentSession = () => !disposed && game.value.matchId === matchId && game.value.team === requestedTeam
  // The first collaboration read is the state boundary for a refresh or
  // re-entry. Never write this browser's still-empty UI before that read: a
  // transient recovery failure used to overwrite the active Draft's clock and
  // lifecycle with defaults.
  await startCollaboration(game.value, {
    matchDeleted: exitDeletedMatch,
    resetPending: () => {
      dirtyRecordIds.clear()
      clearedRecordPlayerIds.clear()
      sharedDraftDirty = false
      sharedScoreDirty = false
      scoreEditRevision += 1
      recordSavesInFlight.clear()
      if (draftSaveTimer) clearTimeout(draftSaveTimer)
    },
    applyState: (state) => {
      if (!isCurrentSession()) return
      // 전/후반 종료 저장 중에 도착한 이전 폴링 응답이 방금 바꾼 H1_done/H2_done 을
      // H1/H2 로 되돌리면 대기방이 "전반전 입장"으로 보인다. 종료 처리 중에는 무시한다.
      if (halfFinishBusy.value) return
      applyingRemoteDraft = true
      // Records are deliberately excluded from sharedState and arrive through
      // their own subcollection, so an ACT correction never replaces the list.
      const previousClockStartedAt = game.value.clockStartedAt
      const previousSeconds = game.value.seconds
      const previousParticipantRole = game.value.participantRole
      const previousLifecycleControl = game.value.lifecycleControl
      Object.assign(game.value, state)
      // Participant authority belongs to this browser session, not the shared
      // Draft state. Late remote snapshots must never disable the primary's
      // clock and lifecycle controls.
      game.value.participantRole = previousParticipantRole
      game.value.lifecycleControl = previousLifecycleControl
      // 시계가 이 화면에서 이미 돌거나 멈춰 있으면 주 분석관 화면이 시계의 주인이다.
      // 일시정지 직전에 보낸 폴링 응답이 늦게 도착해 clockStartedAt 을 되살리면
      // 이후 저장·대기방 이동 때 멈춘 시계가 다시 흐르게 되므로 덮어쓰지 않는다.
      if (isPrimary.value && (paused.value || timer)) {
        game.value.clockStartedAt = previousClockStartedAt
        game.value.seconds = previousSeconds
      }
      homeScore.value = game.value.homeScore
      awayScore.value = game.value.awayScore
      if (!isEditMode && !isPrimary.value) {
        if (state.clockStartedAt) {
          paused.value = false
          if (!timer || previousClockStartedAt !== state.clockStartedAt) startTicking(Number(state.clockStartedAt))
        } else {
          paused.value = true
          if (timer) clearInterval(timer)
          timer = undefined
          // A paused clock has no wall-clock anchor, so its saved seconds are
          // the authority. This also makes a primary's -/+ adjustment visible
          // immediately to the assistant.
          seconds.value = game.value.seconds
        }
        if (state.halfStatus === 'H1_done' || state.halfStatus === 'H2_done' || state.halfStatus === 'final') {
          if (timer) clearInterval(timer)
          timer = undefined
          paused.value = true
          // The primary has ended this half/session. Assistants must not keep
          // entering records against a closed shared Draft.
          void goTeamSelection()
        }
      }
      // 공유 상태의 스코어가 늦게 도착해도 입력 팀 점수는 레코드 기준을 유지한다.
      if (records.value.length) syncOwnScore()
      nextTick(() => { applyingRemoteDraft = false })
    },
    applyRecords: (remoteRecords) => {
      if (!isCurrentSession()) return
      // Polling is eventually consistent. Preserve this device's pending
      // record IDs and merge the rest from the server, rather than replacing
      // the list with an older snapshot while someone is entering quickly.
      const mergedRecords = mergeRemoteRecords(remoteRecords, records.value)
      if (mergedRecords.length === records.value.length && mergedRecords.every((record, index) => record === records.value[index])) return
      applyingRemoteDraft = true
      records.value = mergedRecords
      game.value.records = mergedRecords
      nextTick(() => { applyingRemoteDraft = false })
    },
    applyCards: (remoteCards) => {
      if (!isCurrentSession()) return
      const unchanged = remoteCards.length === game.value.cards.length && remoteCards.every((card, index) =>
        card.player === game.value.cards[index]?.player && card.half === game.value.cards[index]?.half &&
        card.seconds === game.value.cards[index]?.seconds && card.card === game.value.cards[index]?.card,
      )
      if (unchanged) return
      applyingRemoteDraft = true
      game.value.cards = remoteCards
      nextTick(() => { applyingRemoteDraft = false })
    },
    applySetup: (setup) => {
      if (!isCurrentSession()) return
      if (setup.revision < appliedSetupRevision || (setup.revision === appliedSetupRevision && !setup.forceApply)) return
      applyingRemoteDraft = true
      if (applyInputSetup(setup)) appliedSetupRevision = setup.revision
      nextTick(() => { applyingRemoteDraft = false })
    },
  }, initialDraft).catch(() => false)
  // 시작 도중 화면을 나갔으면 여기서 끝낸다. 이후의 기록 저장·시계 시작이 다음 화면의
  // game 상태(다른 경기일 수 있음)에 대해 실행되면 안 된다.
  if (disposed) {
    stopCollaboration()
    return
  }

  // RAW restoration is server-owned. Re-entry never resends a saved ACT table.

  if (!isEditMode && game.value.clockStartedAt) {
    seconds.value = Math.max(seconds.value, Math.floor((Date.now() - game.value.clockStartedAt) / 1000))
  }

  // A clock may only be created by a brand-new primary session. Re-entry and
  // assistant screens must wait for the durable server timestamp instead of
  // silently creating a fresh 00:00 timer from an incomplete old Draft.
  if (!isEditMode) {
    const isFreshStart = seconds.value === 0 && !game.value.clockStartedAt
    if (game.value.clockStartedAt) startTicking()
    else if (!recoveredDraft && isPrimary.value && isFreshStart && (game.value.halfStatus === 'H1' || game.value.halfStatus === 'H2')) {
      startTicking()
      void syncState(game.value).catch(() => false)
    }
    else paused.value = true
  }

  await nextTick()
  draftReady = true
  void loadStadiumGrass()
  if (dirtyRecordIds.size) queueDraftSave()
  nextTick(() => {
    if (tableShown.value) {
      if (tableEl.value && !historyPinned.value && !editingId.value && !peekId.value && !playerPickFor.value) tableEl.value.scrollTop = tableEl.value.scrollHeight
    } else if (tableEl.value) tableEl.value.scrollTop = tableEl.value.scrollHeight
    tableShown.value = true
    if (tableShowTimer) clearTimeout(tableShowTimer)
  })
})

onUnmounted(() => {
  disposed = true
  if (tableShowTimer) clearTimeout(tableShowTimer)
  cancelPress()
  if (timer) clearInterval(timer)
  if (flashTimer) clearTimeout(flashTimer)
  if (draftSaveTimer) clearTimeout(draftSaveTimer)
  stopCollaboration()
})

function togglePause() {
  if (!isPrimary.value) return
  if (isEditMode) return
  if (inputMode.value === '실시간') return // 실시간 모드는 정지 불가
  paused.value = !paused.value
  if (paused.value) {
    if (timer) clearInterval(timer)
  } else {
    startTicking()
  }
  if (!paused.value) {
    tickBaseSeconds = seconds.value
    tickStartedAt = Date.now()
  }
  commitClockState()
  void syncState(game.value).catch(() => false)
}

// 브라우저 confirm 대신 쓰는 화면 안 확인 팝업. 확인=true, 취소·바깥 터치=false 로 끝난다.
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

// 대기방으로 나가기.
// 지금까지의 기록·스코어·경과초를 공유 상태에 저장한 뒤 TeamSelection 으로 나간다.
// 돌아갈 상태는 editReturnStatus 가 있으면 그걸 그대로 쓰고(수정 화면 — 원래 있던
// 화면으로 정확히 복귀), 없으면 진행중인 half 를 정지시키는 것뿐이므로 'H1'/'H2'.
async function exitToLobby() {
  const confirmed = isEditMode
    ? await askConfirm('수정 모드를 끝낼까요?', '수정한 내용을 저장하고 대기방으로 나갑니다.', '수정 끝내기')
    : await askConfirm(
        '대기방으로 나가시겠습니까?',
        paused.value
          ? `${clock.value}에 일시정지된 상태로 대기방으로 나갑니다.`
          : '대기방으로 나가도 경기 시간은 계속 흐릅니다.',
        '나가기',
      )
  if (!confirmed) return

  if (timer) clearInterval(timer)
  timer = undefined
  // 화면 이동이 끝나기 전에 도착한 폴링 응답이 대기방과 공유하는 game 상태를 덮지 않게 한다.
  stopCollaboration()
  saveToStore()

  // 대기방 이동 자체는 half 종료가 아니다.
  // 진행 중이면 clockStartedAt을 그대로 둬 대기방에서도 시간이 흐르게 하고,
  // 사용자가 먼저 일시정지한 경우에만 null로 유지해 정지 상태를 보존한다.
  if (isEditMode || paused.value) game.value.clockStartedAt = null
  game.value.halfStatus = editReturnStatus ?? (half.value === '전반' ? 'H1' : 'H2')

  // 저장 성공 여부가 화면 이동을 막으면 안 된다. 로컬/서버 Draft 저장은 비동기로 시도한다.
  if (isEditMode) {
    if (draftSaveTimer) clearTimeout(draftSaveTimer)
    const changedRecords = records.value.filter(record => dirtyRecordIds.has(record.id))
    if (changedRecords.length) {
      void syncStateRecords(game.value, changedRecords, [...clearedRecordPlayerIds], false).catch(() => false)
    }
    void saveLocal(game.value).catch(() => false)
  } else void saveDraft(game.value).catch(() => false)
  goTeamSelection()
}

// 레코드는 시간순(오래된 것 → 최신)으로 보관한다. 표시할 때만 뒤집는다.
// 플레이 하나 = 레코드 하나이며, 결과(X/B/골존)는 새 레코드가 아니라
// 직전 레코드의 res 를 덮어쓴다. 근거는 docs/03_kpi_terminology.md 참고.
// 이어서 입력/수정하는 경우(resumeHalf) 저장해둔 기록을 그대로 불러온다.
const records = ref<DidRecord[]>(resumeHalf ? [...game.value.records] : [])
let draftSaveTimer: ReturnType<typeof setTimeout> | undefined
// 카드는 이 화면에서 실제로 바뀌었을 때만 서버에 보낸다. 기록 저장(흐르는 초로 매초 발생)
// 때마다 같이 보내면, 카드가 옛 상태인 다른 화면이 매초 그 목록으로 덮어써 카드가 깜빡인다.
let sharedDraftDirty = false
let sharedScoreDirty = false
let scoreEditRevision = 0
const dirtyRecordIds = new Set<string>()
const clearedRecordPlayerIds = new Set<string>()
const recordSavesInFlight = new Map<string, string>()
// Card mutations are independent events, but they still need one browser-side
// order. Without this chain a watcher write and a "목록 추가" write can race,
// making an otherwise saved card appear only after refresh.
let cardSaveChain: Promise<unknown> = Promise.resolve()

function markRecordDirty(recordId: string) {
  dirtyRecordIds.add(recordId)
}

function markRecordPlayerSet(recordId: string) {
  dirtyRecordIds.add(recordId)
  clearedRecordPlayerIds.delete(recordId)
}

function markRecordPlayerClear(recordId: string) {
  dirtyRecordIds.add(recordId)
  clearedRecordPlayerIds.add(recordId)
}

function persistCards() {
  markLocalCards(game.value)
  cardSaveChain = cardSaveChain
    .catch(() => undefined)
    .then(() => syncCards(game.value))
    .catch(() => false)
  return cardSaveChain
}

function queueDraftSave(shared = true) {
  if (disposed || !draftReady || applyingRemoteDraft) return
  // Snapshot/ACK application and score recalculation are not local edits.
  // Cards and substitutions have their own explicit event saves.
  if (!dirtyRecordIds.size) return
  sharedDraftDirty = sharedDraftDirty || shared
  // Offline/reload protection is immediate. Only the network write is debounced.
  const localDirtyRecords = records.value.filter(record => dirtyRecordIds.has(record.id))
  markLocalRecords(localDirtyRecords)
  saveToStore()
  void saveLocal(game.value).catch(() => false)
  if (draftSaveTimer) clearTimeout(draftSaveTimer)
  draftSaveTimer = setTimeout(() => {
    const sendShared = sharedDraftDirty
    sharedDraftDirty = false
    if (!sendShared || disposed) return
    const changedIds = new Set(dirtyRecordIds)
    const changedRecords = records.value.filter(record => changedIds.has(record.id) &&
      recordSavesInFlight.get(record.id) !== JSON.stringify(record))
    const clearedPlayerIds = [...clearedRecordPlayerIds].filter(id => changedRecords.some(record => record.id === id))
    const sentFingerprints = new Map(changedRecords.map(record => [record.id, JSON.stringify(record)]))
    if (!changedRecords.length && !clearedPlayerIds.length) return
    for (const [id, fingerprint] of sentFingerprints) recordSavesInFlight.set(id, fingerprint)
    // Ordinary ACTs do not carry clock/lifecycle. A local goal/result change
    // still saves its derived score atomically with the affected record.
    // 수정 화면은 시계·반 상태를 보내면 안 되므로 점수만 보낸다('score').
    const sendScore = sharedScoreDirty
    const sentScoreRevision = scoreEditRevision
    saveToStore()
    const save = syncStateRecords(game.value, changedRecords, clearedPlayerIds, sendScore && isEditMode ? 'score' : sendScore)
    void save.then((ok) => {
      if (!ok) return
      if (sendScore && scoreEditRevision === sentScoreRevision) sharedScoreDirty = false
      for (const id of changedIds) {
        const current = records.value.find(record => record.id === id)
        if (current && JSON.stringify(current) === sentFingerprints.get(id)) {
          dirtyRecordIds.delete(id)
          if (clearedPlayerIds.includes(id)) clearedRecordPlayerIds.delete(id)
        }
      }
    }).catch(() => false).finally(() => {
      for (const [id, fingerprint] of sentFingerprints) {
        if (recordSavesInFlight.get(id) === fingerprint) recordSavesInFlight.delete(id)
      }
    })
  }, 80)
}

// 최종 RAW 갱신 요청 중에는 버튼을 잠그고 스피너를 보여 중복 클릭을 막는다.
const finalCorrectionBusy = ref(false)

async function completeFinalCorrection() {
  if (finalCorrectionBusy.value) return
  if (!isPrimary.value || game.value.recorderLevel !== 'advanced') {
    alert('ADVANCED 주 분석관만 최종 RAW를 갱신할 수 있습니다.')
    return
  }
  const confirmed = await askConfirm(
    '수정을 완료하시겠습니까?',
    '수정한 내용을 최종 RAW에 반영합니다.',
    '수정 완료',
  )
  if (!confirmed || finalCorrectionBusy.value) return
  finalCorrectionBusy.value = true
  saveToStore()
  game.value.halfStatus = 'final'
  try {
    await finalizeAdvanced(game.value)
    goTeamSelection()
  } catch (error) {
    game.value.halfStatus = 'H2_done'
    finalCorrectionBusy.value = false
    alert(error instanceof Error ? error.message : '최종 RAW 갱신에 실패했습니다.')
  }
}

async function exitFinalCorrection() {
  const confirmed = await askConfirm(
    '수정 화면에서 나가시겠습니까?',
    '수정한 내용은 최종 RAW에 반영되지 않습니다.',
    '나가기',
  )
  if (!confirmed) return
  game.value.halfStatus = 'final'
  game.value.clockStartedAt = null
  goTeamSelection()
}

watch(records, () => queueDraftSave(), { deep: true })

// 입력 중인 팀. TeamSelection 에서 team 쿼리로 넘어온다.
const team = computed(() => (route.query.team === 'away' ? 'away' : 'home'))
// 진영은 입력하는 팀 기준이다. 홈/원정 기록 소속은 유지하고 표시 순서만 바꾼다.
const ownTeamOnLeft = computed(() => (gi_part.value === 'L') === (half.value === '전반'))
const leftTeam = computed(() => ownTeamOnLeft.value ? team.value : (team.value === 'home' ? 'away' : 'home'))
const rightTeam = computed(() => leftTeam.value === 'home' ? 'away' : 'home')
const leftTeamName = computed(() => leftTeam.value === 'home' ? home.value : away.value)
const rightTeamName = computed(() => rightTeam.value === 'home' ? home.value : away.value)
const leftScore = computed(() => leftTeam.value === 'home' ? homeScore.value : awayScore.value)
const rightScore = computed(() => rightTeam.value === 'home' ? homeScore.value : awayScore.value)
// 입력 중인 팀의 스코어는 GOAL 결과 레코드 수에서 다시 계산한다. 골을 넣을 때 ++ 만
// 하면 기록을 삭제하거나 결과를 B/X/선방 등으로 고쳤을 때 점수가 내려가지 않는다.
function syncOwnScore() {
  const goals = records.value.filter(r => r.res === 'GOAL').length
  const previous = team.value === 'away' ? awayScore.value : homeScore.value
  if (team.value === 'away') awayScore.value = goals
  else homeScore.value = goals
  if (previous !== goals && !applyingRemoteDraft && dirtyRecordIds.size) {
    sharedScoreDirty = true
    scoreEditRevision += 1
  }
}
watch(records, syncOwnScore, { deep: true })
const squad = computed<MatchSquadPlayer[]>(() => {
  return team.value === 'away' ? game.value.squads.away : game.value.squads.home
})
const editingId = ref<string | null>(null)

// 지금 보고 있는 half(전반/후반)의 레코드만 추린다. half 태그가 없는 과거 레코드는
// 전반(H1)으로 취급한다 — 이 필드가 생기기 전에 만들어진 세션 데이터를 위한 대비다.
// 전·후반 레코드가 한 배열에 섞이면 4초 룰이 반 경계를 넘어 잘못 이어진다(§6.1 버그).
const visibleRecords = computed(() => records.value.filter(r => (r.half ?? 'H1') === halfCode.value))

// 진행 중인 루트도 매번 판정한다. 그래야 DAP 존(구역 1~6)에 찍는 순간
// 그 루트가 UTP 로 확정되어 진입 레코드 + 직전 2개에 선수 입력 버튼이 바로 뜬다.
// (DAP 존에 못 들어갔고 슛도 없으면 여전히 UPP 라 뜨지 않는다)
const previewScope = computed(() => `${String(route.query.matchId ?? '')}:${team.value === 'away' ? 'A' : 'H'}`)
const analysis = computed(() => previewInput(visibleRecords.value, halfCode.value, previewScope.value))
watch([visibleRecords, halfCode, previewScope], () => {
  scheduleInputPreview(visibleRecords.value, halfCode.value, previewScope.value)
}, { deep: true, immediate: true })

// 가안 행 시간: 위치를 찍은 순간에 멈춘다.
// 확정되는 레코드의 시간도 가안 행에 보이던 값과 같게 draftSeconds 를 쓴다.
const pendingSeconds = ref<number | null>(null)
// 수정 화면 전용: 기록표에서 누른 기록의 시각. 시계에 이 시각을 보여주고, 새로 입력하는
// 기록도 이 시각으로 만들어 그 행 바로 뒤에 끼워 넣는다(예: 00:01 기록은 가장 가까운 00:09
// 행을 눌러 넣은 뒤 시간만 고친다). null 이면 확정된 half 종료 시각(seconds)을 쓴다.
const anchorSeconds = ref<number | null>(null)
const historyPinned = ref(false)
const clockSeconds = computed(() => ((isEditMode || historyPinned.value) && anchorSeconds.value !== null ? anchorSeconds.value : seconds.value))
const draftSeconds = computed(() =>
  pendingSeconds.value === null ? clockSeconds.value : pendingSeconds.value
)
// 수정 화면에서 기존 기록 사이에 끼워 넣은 레코드를 시간 자리로 정렬한다. 같은 초의 기존 기록
// 뒤에 오도록 seq 를 지금까지 가장 큰 값 다음으로 준다 — didLogic 의 seq 카운터는 화면을 새로
// 열면 0 부터 다시 세므로, 불러온 기록보다 작은 seq 가 나와 앞쪽으로 끼어들 수 있다.
function placeInsertedRecords(ids: string[]) {
  let maxSeq = records.value.reduce((max, r) => Math.max(max, r.seq ?? 0), 0)
  for (const id of ids) {
    const rec = records.value.find(r => r.id === id)
    if (rec) rec.seq = ++maxSeq
  }
  records.value.sort((a, b) => (a.seconds - b.seconds) || ((a.seq ?? 0) - (b.seq ?? 0)))
  lastInsertedId.value = ids[ids.length - 1] ?? null
}
// 수정 화면에서 마지막으로 끼워 넣은 기록. 표를 맨 아래가 아니라 이 행으로 스크롤한다.
const lastInsertedId = ref<string | null>(null)

// 표시용 행. 시간순 그대로 — 가장 최근 기록이 맨 아래에 온다.
const rows = computed(() => {
  const flags = analysis.value.flags
  const list = visibleRecords.value
    .map((r, i) => ({
      id: r.id,
      no: i + 1,
      time: formatMatchClock(r.seconds, r.half ?? 'H1'),
      act: r.act,
      result: r.res, // 성공이면 'O' 를 그대로 보여준다
      area: String(r.area),
      // DAP 로 인정된 레코드에만 선수를 입력한다.
      // 레거시 조건과 동일 — `is_tap == 1 && act 있음` (APK DPlayInputFragment:1661).
      //
      // X/B 로 끝난 액트 레코드(P|B, P|X)도 액트는 성립하므로 대상이 된다. 단독인
      // 경우는 레거시 규칙(UTP 는 포인트 2개 이상)에 의해 UPP 로 강등되어 자동 제외되고,
      // 뒤따라 생기는 act 없는 결과 레코드도 isDap = !!act 규칙으로 자동 제외된다.
      // 자책골(OWN)은 TAP·DAP 집계에서 빠지지만, 지정을 고치거나 지울 수 있게 선수 버튼은 남긴다.
      isDap: (flags.get(r.id)?.isDap ?? false) || r.playerId === 'OWN',
      playerName: r.playerId === 'OWN' ? 'OWN' : squad.value.find(p => p.playerId === r.playerId)?.name ?? '',
      // 한 번이라도 수정된 기록은 No 옆에 점으로 계속 표시한다(이 브라우저에 남긴 id 기준).
      edited: editedIds.value.has(r.id),
      draft: false,
      pk: isPkRecord(r),
    }))
  // 위치만 찍고 아직 액트를 안 고른 상태 — 확정 레코드가 아니라 표시 전용 "가안" 행이다.
  // records.value 에는 안 들어가므로 채점 로직(computeAttackPaths 등)에는 전혀 영향이 없다.
  // 수정 중일 때는 안 보여준다(수정 중엔 pendingPos 가 그 레코드의 임시 위치라 다른 의미다).
  // 슛(S/H/R)은 클릭 즉시 records 에 실제 레코드로 들어가므로(res:'O') 위 .map() 에서
  // 이미 표시된다 — C/P/K/F 가 결과를 기다리는 동안 그대로 보이는 것과 같다.
  if (!editingId.value && pendingPos.value) {
    // 수정 화면에서는 새 기록이 그 시각 자리에 끼워지므로, 가안 행도 같은 자리(같은 초의
    // 기존 기록 뒤)에 보여준다. 번호는 그 뒤 행들까지 하나씩 밀어서 다시 매긴다.
    const at = isEditMode || historyPinned.value
      ? visibleRecords.value.filter(r => r.seconds <= draftSeconds.value).length
      : list.length
    list.splice(at, 0, {
      id: '__draft__', no: at + 1, time: formatMatchClock(draftSeconds.value, halfCode.value),
      act: '', result: '', area: areaFromPos(pendingPos.value),
      isDap: false, playerName: '', edited: false, draft: true, pk: false,
    })
    for (let i = at + 1; i < list.length; i++) list[i]!.no = i + 1
  }
  return list
})

// 수정 화면 전용: 이 팀·이 하프의 슈팅(S/H/R) 기록 목록. 고르면 기록표를 그 행으로 옮긴다.
const SHOOT_KEYS = new Set(['S', 'H', 'R'])
// DTP 루트(C/P/K/F 뒤에 이어진 슛)에 속한 슈팅은 목록에 (DTP)로 표시한다. 단독슛(STP)은 제외.
const dtpRecordIds = computed(() => new Set(analysis.value.paths.filter(p => p.type === 'DTP').flatMap(p => p.recordIds)))
const shootRows = computed(() => rows.value
  .filter(r => !r.draft && SHOOT_KEYS.has(r.act))
  .map(r => ({ ...r, isDtp: dtpRecordIds.value.has(r.id) })))
// 대기방 Error-Time과 같은 기준: 현재 half에서 같은 초에 기록이 둘 이상 있다.
const errorTimeRows = computed(() => {
  const bySecond = new Map<number, { id: string; no: number }[]>()
  visibleRecords.value.forEach((record, index) => {
    const group = bySecond.get(record.seconds) ?? []
    group.push({ id: record.id, no: index + 1 })
    bySecond.set(record.seconds, group)
  })
  return [...bySecond.entries()]
    .filter(([, group]) => group.length > 1)
    .map(([seconds, group]) => ({ seconds, time: formatMatchClock(seconds, halfCode.value),
      ids: group.map(record => record.id), nos: group.map(record => record.no) }))
    .sort((a, b) => a.seconds - b.seconds)
})
const shootMenuOpen = ref(false)
const shootMenuEl = ref<HTMLElement | null>(null)
const errorTimeMenuOpen = ref(false)
const errorTimeMenuEl = ref<HTMLElement | null>(null)
const jumpedRowId = ref<string | null>(null)
const jumpedErrorIds = ref(new Set<string>())
let jumpedTimer: ReturnType<typeof setTimeout> | undefined
// 목록 바깥을 누르면 닫는다.
function closeShootMenuOnOutside(e: PointerEvent) {
  if (shootMenuEl.value?.contains(e.target as Node) || errorTimeMenuEl.value?.contains(e.target as Node)) return
  shootMenuOpen.value = false
  errorTimeMenuOpen.value = false
}
watch([shootMenuOpen, errorTimeMenuOpen], ([shootOpen, errorOpen]) => {
  if (shootOpen || errorOpen) document.addEventListener('pointerdown', closeShootMenuOnOutside, true)
  else document.removeEventListener('pointerdown', closeShootMenuOnOutside, true)
})
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', closeShootMenuOnOutside, true)
  clearTimeout(jumpedTimer)
})
function jumpToShoot(id: string) {
  shootMenuOpen.value = false
  scrollRowIntoView(id)
  jumpedRowId.value = id
  jumpedErrorIds.value = new Set()
  clearTimeout(jumpedTimer)
  jumpedTimer = setTimeout(() => { jumpedRowId.value = null }, 1600)
}
function jumpToErrorTime(ids: string[]) {
  errorTimeMenuOpen.value = false
  if (!ids.length) return
  scrollRowIntoView(ids[0]!)
  jumpedRowId.value = null
  jumpedErrorIds.value = new Set(ids)
  clearTimeout(jumpedTimer)
  jumpedTimer = setTimeout(() => { jumpedErrorIds.value = new Set() }, 1600)
}

// 최신 기록이 맨 아래에 쌓이므로, 기록이 늘면 표를 아래로 붙여준다.
const tableEl = ref<HTMLElement | null>(null)
// 진입 직후 맨 아래로 내리기 전에는 기록표를 숨겨, 맨 위가 잠깐 보였다가 내려가지 않게 한다.
const tableShown = ref(false)
let tableShowTimer: ReturnType<typeof setTimeout> | undefined
// 수정 화면 전용: 기록표를 눌러서 넓히면(경기장이 위로 줄어들며) 더 많은 액트를 한 번에 본다.
const tableExpanded = ref(false)
// 템플릿에 긴 문자열 리터럴을 직접 두면 에디터 자동 포맷터가 줄바꿈을 문자열 안에 넣어
// 컴파일 에러를 내는 일이 반복돼서, 라벨을 computed로 빼 템플릿에는 짧은 표현식만 남긴다.
const tableToggleLabel = computed(() => tableExpanded.value ? '▼ 기록 접기' : '▲ 기록 더보기')

// 외부 노출용 코드 보기. 경기 시각을 두 번 빠르게 터치하면 기록표가 원본 데이터 표 + JSON 로그로 바뀐다.
// 표시만 바꾸므로 입력·저장 로직에는 영향이 없다. 원래 기록표는 숨겨둔 채 그대로 유지한다.
const codeView = ref(false)
const codeTableEl = ref<HTMLElement | null>(null)
const codeLogEl = ref<HTMLElement | null>(null)
const DOUBLE_TAP_MS = 350
let lastClockTapAt = 0
function onClockTap(e: PointerEvent) {
  if (e.pointerType === 'mouse' && e.button !== 0) return
  const now = Date.now()
  if (now - lastClockTapAt < DOUBLE_TAP_MS) {
    lastClockTapAt = 0
    codeView.value = !codeView.value
  } else {
    lastClockTapAt = now
  }
}
function fmtPos(v?: number) {
  return typeof v === 'number' ? `${v.toFixed(2)}%` : ''
}
const codeRows = computed(() => visibleRecords.value.map(r => ({
  id: r.id,
  // 선수 입력 대상(DAP)인데 아직 선수를 고르지 않은 기록. 원래 표의 Select 버튼 자리.
  playerPending: !r.playerId && (analysis.value.flags.get(r.id)?.isDap ?? false),
  time: `${r.half ?? 'H1'} ${formatMatchClock(r.seconds, r.half ?? 'H1')}`,
  act: r.act,
  res: r.res,
  area: String(r.area),
  posX: fmtPos(r.posX),
  posY: fmtPos(r.posY),
  player: r.playerId ?? '',
})))
// 로그는 최근 기록만 보여준다(오래된 줄은 화면 밖이라 그릴 필요가 없다).
const CODE_LOG_LIMIT = 40
const codeLogLines = computed(() => visibleRecords.value.slice(-CODE_LOG_LIMIT).map(r => {
  const half = r.half ?? 'H1'
  const raw: Record<string, unknown> = {
    id: r.id, half, seconds: r.seconds, act: r.act, res: r.res, area: r.area,
  }
  if (typeof r.posX === 'number') raw.posX = Number(r.posX.toFixed(4))
  if (typeof r.posY === 'number') raw.posY = Number(r.posY.toFixed(4))
  if (r.playerId) raw.playerId = r.playerId
  else if (analysis.value.flags.get(r.id)?.isDap) raw.playerId = null
  if (r.isShot) raw.isShot = true
  if (r.isPk) raw.isPk = true
  return { id: r.id, head: `${half} ${formatMatchClock(r.seconds, half)}`, json: JSON.stringify(raw) }
}))
function scrollCodeViewToBottom() {
  nextTick(() => {
    if (codeTableEl.value) codeTableEl.value.scrollTop = codeTableEl.value.scrollHeight
    if (codeLogEl.value) codeLogEl.value.scrollTop = codeLogEl.value.scrollHeight
  })
}
watch(codeView, on => { if (on) scrollCodeViewToBottom() })
watch(() => visibleRecords.value.length, () => { if (codeView.value) scrollCodeViewToBottom() })

const rangeMode = ref(false)
const rangeStartId = ref<string | null>(null)
const rangeEndId = ref<string | null>(null)
const rangeEditingOpen = ref(false)
const rangeDelta = ref(0)
function toggleRangeMode() { rangeMode.value = !rangeMode.value; rangeStartId.value = null; rangeEndId.value = null; rangeEditingOpen.value = false; rangeDelta.value = 0 }
const rangeIndices = computed(() => {
  if (!rangeStartId.value || !rangeEndId.value) return null
  const ids = visibleRecords.value.map(r => r.id)
  const a = ids.indexOf(rangeStartId.value), b = ids.indexOf(rangeEndId.value)
  if (a < 0 || b < 0) return null
  return [Math.min(a, b), Math.max(a, b)] as const
})
const rangeSelectedIds = computed(() => {
  const idx = rangeIndices.value
  if (!idx) return new Set<string>()
  return new Set(visibleRecords.value.slice(idx[0], idx[1] + 1).map(r => r.id))
})
function tapRangeRow(id: string) {
  if (rangeEditingOpen.value) return
  if (!rangeStartId.value || rangeEndId.value) { rangeStartId.value = id; rangeEndId.value = null }
  else rangeEndId.value = id
}
// 수정된 기록은 기록표 No 옆에 청록색 점을 계속 표시한다. 서버에는 저장하지 않고 이 브라우저에만
// 경기·팀별로 id 를 남긴다 — 레코드의 edited 필드는 서버 동기화로 레코드가 다시 들어오면 빠지기 때문이다.
const editedIds = ref(new Set<string>())
const editedStorageKey = computed(() => `cid-edited:${previewScope.value}`)
watch(editedStorageKey, key => {
  try {
    const saved = JSON.parse(localStorage.getItem(key) || '[]')
    editedIds.value = new Set(Array.isArray(saved) ? saved.map(String) : [])
  } catch {
    editedIds.value = new Set()
  }
}, { immediate: true })
function markEdited(rec: { id: string; edited?: boolean }) {
  rec.edited = true
  markRecordDirty(rec.id)
  if (editedIds.value.has(rec.id)) return
  editedIds.value = new Set(editedIds.value).add(rec.id)
  try {
    localStorage.setItem(editedStorageKey.value, JSON.stringify([...editedIds.value]))
  } catch { /* 저장 공간을 못 쓰면 이 화면에서만 표시한다 */ }
}
function openRangeEdit() { if (rangeIndices.value) { rangeDelta.value = 0; rangeEditingOpen.value = true } }
function stepRangeDelta(delta: number) { rangeDelta.value += delta }
function cancelRangeEdit() { rangeEditingOpen.value = false }
// 취소는 수정 바만 닫고 고른 구간과 구간 모드는 유지한다. 닫기는 델타를 적용하지 않고 구간 수정 모드 자체를 끝낸다.
function closeRangeMode() { if (rangeMode.value) toggleRangeMode() }
function applyRangeEdit() {
  const ids = rangeSelectedIds.value
  if (ids.size && rangeDelta.value) {
    for (const rec of records.value) if (ids.has(rec.id)) { rec.seconds = Math.max(0, rec.seconds + rangeDelta.value); markEdited(rec) }
    records.value.sort((a, b) => (a.seconds - b.seconds) || ((a.seq ?? 0) - (b.seq ?? 0)))
    game.value.records = records.value
  }
  toggleRangeMode()
}
function deleteRangeRecords() {
  const ids = new Set(rangeSelectedIds.value)
  if (!ids.size) return
  if (!confirm(`선택한 기록 ${ids.size}개를 삭제하시겠습니까?`)) return

  const deletesGoal = records.value.some(rec => ids.has(rec.id) && rec.res === 'GOAL')
  records.value = records.value.filter(rec => !ids.has(rec.id))
  syncOwnScore()
  saveToStore()
  game.value.records = records.value
  if (peekId.value && ids.has(peekId.value)) peekId.value = null
  if (playerPickFor.value && ids.has(playerPickFor.value)) playerPickFor.value = null
  if (pendingShot.value && ids.has(pendingShot.value.id)) pendingShot.value = null
  void Promise.all([...ids].map(id => removeRecord(game.value, id, deletesGoal && (isEditMode ? 'score' : true)))).catch(() => false)
  toggleRangeMode()
}

// ---- 기록 보기(짧은 클릭) / 수정(길게 눌러서 진입) ----
// PPT 슬라이드 26-27: 수정할 데이터를 길게 클릭 → 시간 수정 → 적용/삭제/취소.
// 짧게 클릭하면 그 레코드의 위치를 경기장에 잠깐 보여주기만 한다(수정 아님).
const peekId = ref<string | null>(null)
const editSeconds = ref(0)
// 수정 중인 레코드의 액트/위치/결과 "임시값". 적용을 눌러야 실제 레코드에 반영된다.
// 수정 모드에서는 경기장 클릭·액트 클릭·결과 클릭이 새 레코드를 만들지 않고 이 값만 바꾼다.
const editAct = ref<ActCode>('')
const editPos = ref<{ x: number; y: number } | null>(null)
// 원래 결과가 X/B 였던 레코드는 X↔B 로 고칠 수 있다. 결과가 X/B 가 아닌 액트 레코드
// (C/P/K/F/S/H/R)는 editResConvertible 로 표시해, X/B 를 누르면 액트를 X/B 단독 레코드
// (act='')로 바꿀 수 있게 한다 — 액트 버튼을 누르면 그 액트로 바뀌는 것과 같은 방식이다.
const editRes = ref<'X' | 'B' | null>(null)
const editResConvertible = ref(false)
// 반대로 액트 없는 X/B 단독 레코드는 C/P/K/F/S/H/R 을 누르면 그 액트 레코드(res 'O')로 바꾼다.
// X/B 를 다시 누르면 액트 없는 X/B 레코드로 되돌린다. 적용을 눌러야 반영된다.
const editActConvertible = ref(false)
// 액트가 있는 X/B 레코드(예: P|B)는 선택된 X/B 를 한 번 더 누르면 결과를 지워 'O'(진행중)로 되돌린다.
const editResClearable = ref(false)
// X/B 로 바꿨다가 같은 버튼을 다시 눌러 되돌릴 때 복원할 원래 액트.
const editOrigAct = ref<ActCode>('')
// applyResult() 는 X/B 를 누른 비-슛 액트에 대해 "액트 레코드(res 도 채움) + 그 결과만
// 나타내는 act='' 레코드"를 항상 짝으로 만든다. 둘은 늘 같은 res 값을 가져야 하므로,
// 한쪽을 수정하면 짝도 같이 바꿔준다. (예: 17번 P|B 와 18번 (빈 act)|B)
const editPairedId = ref<string | null>(null)
// 슛(GOAL/GB/GX/H/HX/L/LX/R/RX) 레코드를 수정 중일 때만 쓰는 골대 좌표 임시값.
// 이 값이 있어야만(=슛 레코드를 수정 중일 때만) 골대 UI(.goal)가 활성화돼 다시 찍을 수
// 있다 — 그냥 보기(peek)만 하는 중엔 null 로 유지해 클릭해도 아무 반응이 없게 막는다.
const editShootZone = ref<GoalZoneResult | null>(null)
const editShootPos = ref<{ x: number; y: number } | null>(null)
const editShootDspRange = ref<boolean | undefined>(undefined)
// 슛 기록을 수정하다 액트를 바꾸면(S→P, S→H 등) 골대 좌표를 지운다. 적용할 때까지 골대를
// 다시 찍지 않았으면 결과를 'O'(진행중)로 되돌리고 슛 좌표·슛 표시도 지운다.
const editShootCleared = ref(false)
/** rec 와 짝을 이루는 결과 레코드의 id 를 찾는다. 없으면 null. */
function findPairedResultRecordId(rec: DidRecord): string | null {
  const idx = records.value.findIndex(r => r.id === rec.id)
  if (idx < 0) return null
  if (!rec.act) {
    const prev = records.value[idx - 1]
    return prev && prev.act && prev.res === rec.res ? prev.id : null
  }
  const next = records.value[idx + 1]
  return next && !next.act && next.res === rec.res ? next.id : null
}
const editPlayerEligible = computed(() => {
  if (!editingId.value) return false
  const preview = records.value.map(r => r.id === editingId.value && editPos.value
    ? { ...r, posX: editPos.value.x, posY: editPos.value.y, area: Number(areaFromPos(editPos.value)) }
    : r)
  const result = computeAttackPaths(preview.filter(r => (r.half ?? 'H1') === halfCode.value), { closeTrailing: true })
  const flags = result.flags.get(editingId.value)
  const path = result.paths.find(p => p.recordIds.includes(editingId.value!))
  const rec = records.value.find(r => r.id === editingId.value)
  return !!flags?.isDap || path?.ptype === 'DTP' || path?.ptype === 'STP' || (!!rec && canBeOwnGoal(rec))
})
watch(editPlayerEligible, eligible => {
  if (eligible || !editingId.value) return
  const preview = records.value.map(r => r.id === editingId.value && editPos.value
    ? { ...r, posX: editPos.value.x, posY: editPos.value.y, area: Number(areaFromPos(editPos.value)) }
    : r)
  const result = computeAttackPaths(preview.filter(r => (r.half ?? 'H1') === halfCode.value), { closeTrailing: true })
  const path = result.paths.find(p => p.recordIds.includes(editingId.value!))
  const affected = new Set(path?.recordIds ?? [editingId.value])
  for (const rec of records.value) {
    if (affected.has(rec.id)) {
      rec.playerId = undefined
      markRecordPlayerClear(rec.id)
    }
  }
  if (playerPickFor.value === editingId.value) playerPickFor.value = null
})
let pressTimer: ReturnType<typeof setTimeout> | undefined
let longPressed = false
let pressedPointer: { id: number; x: number; y: number } | null = null

function startPress(id: string, event: PointerEvent) {
  if (!event.isPrimary || event.button !== 0) return
  cancelPress()
  longPressed = false
  pressedPointer = { id: event.pointerId, x: event.clientX, y: event.clientY }
  ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
  if (rangeMode.value) { if (rangeIndices.value) pressTimer = setTimeout(() => { longPressed = true; openRangeEdit() }, 500); return }
  pressTimer = setTimeout(() => { longPressed = true; openEdit(id) }, 500)
}
function cancelPress() {
  if (pressTimer) clearTimeout(pressTimer)
  pressTimer = undefined
  pressedPointer = null
}
/** Small finger/pen jitter is allowed; scrolling cancels the press. */
function movePress(event: PointerEvent) {
  if (!pressedPointer || pressedPointer.id !== event.pointerId) return
  if (Math.hypot(event.clientX - pressedPointer.x, event.clientY - pressedPointer.y) > 10) cancelPress()
}
function endPress(id: string, event: PointerEvent) {
  if (!pressedPointer || pressedPointer.id !== event.pointerId) return
  cancelPress()
  if (!longPressed) clickRecord(id)
}
// 아직 확정 안 된 새 입력(경기장 클릭 후 액트/결과를 고르는 중인 가안)을 버린다.
// 위쪽 기록을 눌러 옛 데이터를 보러 가는 순간, 하던 새 입력은 이어갈 수 없으므로 지운다.
function clearPendingEntry() {
  pendingPos.value = null
  pendingCell.value = null
  pendingShot.value = null
  flashCell.value = null
  if (flashTimer) clearTimeout(flashTimer)
  // 골대 프레임 안에서 확정 전(B/GOAL/X 누르기 전) 임시로 찍어둔 위치도 여기서 같이
  // 지운다 — 안 지우면 다른 레코드를 보러 갔다가 그 레코드의 B/GOAL/X를 눌렀을 때 지금
  // 레코드와 무관한 옛 좌표가 엉뚱하게 다시 적용된다.
  pendingFramePos.value = null
  pendingOuterScreenPos.value = null
  pendingOuterResult.value = null
}
function clickRecord(id: string) {
  if (rangeMode.value) { tapRangeRow(id); return }
  // 다른 기록을 선택하면 현재 열려 있던 수정 모드를 닫는다.
  // 수정 중인 행의 버튼/입력 상태가 다른 행으로 남지 않도록 한다.
  if (editingId.value && editingId.value !== id) {
    cancelEdit()
  }
  clearPendingEntry()
  lastInsertedId.value = null
  // 같은 기록을 다시 눌러도 보기를 끄지 않고 계속 그 기록을 보여준다.
  peekId.value = id
  pinHistory(id)
  if (isEditMode && !peekId.value) anchorSeconds.value = null
}
function pinHistory(id: string) {
  if (!isPrimary.value && !isEditMode) historyPinned.value = true
  if (isEditMode || historyPinned.value) anchorSeconds.value = records.value.find(r => r.id === id)?.seconds ?? null
}
async function followLatestRecords() {
  if (editingId.value || playerPickFor.value) return
  clearPendingEntry()
  peekId.value = null
  anchorSeconds.value = null
  historyPinned.value = false
  await nextTick()
  if (tableEl.value) tableEl.value.scrollTop = tableEl.value.scrollHeight
}
function openEdit(id: string) {
  pinHistory(id)
  if (editingId.value && editingId.value !== id) cancelEdit()
  clearPendingEntry()
  lastInsertedId.value = null
  peekId.value = null
  const rec = records.value.find(r => r.id === id)
  if (!rec) return
  editingId.value = id
  editSeconds.value = rec.seconds
  editAct.value = rec.act
  editPos.value = rec.posX !== undefined && rec.posY !== undefined ? { x: rec.posX, y: rec.posY } : null
  editRes.value = rec.res === 'X' || rec.res === 'B' ? rec.res : null
  editResConvertible.value = !!rec.act && rec.res !== 'X' && rec.res !== 'B'
  editActConvertible.value = !rec.act && (rec.res === 'X' || rec.res === 'B')
  editResClearable.value = !!rec.act && (rec.res === 'X' || rec.res === 'B')
  editOrigAct.value = rec.act
  editPairedId.value = editRes.value ? findPairedResultRecordId(rec) : null
  editShootCleared.value = false
  // 골대 좌표가 없는 옛 기록도 결과(GB/GOAL/GX 등)만으로 골대 수정을 켠다.
  if (GOAL_ZONE_RESULTS.has(rec.res)) {
    editShootZone.value = rec.res as GoalZoneResult
    editShootPos.value = rec.shootPosX !== undefined && rec.shootPosY !== undefined
      ? { x: rec.shootPosX, y: rec.shootPosY }
      : null
    editShootDspRange.value = rec.shootDspRange
  } else {
    editShootZone.value = null
    editShootPos.value = null
    editShootDspRange.value = undefined
  }
}
function stepEditSeconds(delta: number) {
  editSeconds.value = Math.max(0, editSeconds.value + delta)
}
const editSecond = computed(() => editSeconds.value % 60)
function stepEditMinute(delta: number) {
  editSeconds.value = Math.max(0, editSeconds.value + delta * 60)
}
function stepEditSecond(delta: number) {
  editSeconds.value = Math.max(0, editSeconds.value + delta)
}
// 기록표의 수정 중인 줄에 "적용하면 이렇게 바뀐다"를 미리 보여준다. applyEdit() 와 같은 규칙으로
// act/res/area 만 계산하고 실제 레코드는 건드리지 않는다.
const editPreview = computed(() => {
  const rec = records.value.find(r => r.id === editingId.value)
  if (!rec) return null
  let act: string = editAct.value
  let res: string = rec.res
  if (editResClearable.value && !editRes.value && (res === 'X' || res === 'B')) res = 'O'
  else if (editRes.value && (res === 'X' || res === 'B')) res = editRes.value
  if (editActConvertible.value && editAct.value && !editRes.value && (res === 'X' || res === 'B')) res = 'O'
  if (editResConvertible.value && editRes.value) {
    act = ''
    res = editRes.value
  }
  if (editShootCleared.value && !editShootZone.value && GOAL_ZONE_RESULTS.has(res)) res = 'O'
  const area = editPos.value ? areaFromPos(editPos.value) : String(rec.area)
  return { act, result: res, area }
})
function applyEdit() {
  const rec = records.value.find(r => r.id === editingId.value)
  if (rec) {
    rec.seconds = editSeconds.value
    rec.act = editAct.value
    markEdited(rec)
    const outer = pendingOuterResult.value
    if (outer?.id === rec.id && ['S', 'H', 'R'].includes(editAct.value) && !editRes.value) {
      rec.res = outer.zone
      rec.shootPosX = outer.point.x
      rec.shootPosY = outer.point.y
      rec.shootDspRange = isWithinGoalOneMeter(outer.point)
      rec.isShot = true
    }
    // 슛 기록의 액트를 바꾸고 골대를 다시 찍지 않았으면 골대 결과·좌표를 지우고 진행중('O')으로 둔다.
    if (editShootCleared.value && !editShootZone.value && GOAL_ZONE_RESULTS.has(rec.res)) {
      rec.res = 'O'
      rec.isShot = SHOOT_KEYS.has(rec.act)
      rec.shootPosX = undefined
      rec.shootPosY = undefined
      rec.shootDspRange = undefined
      if (pendingShot.value?.id === rec.id) pendingShot.value = null
    }
    if (editPos.value) {
      rec.posX = editPos.value.x
      rec.posY = editPos.value.y
      rec.area = Number(areaFromPos(editPos.value))
    }
    // 수정에서도 R 이 PK 점 근처면 PK(11m 위치로 맞춤), 아니면 PK 해제.
    // (액트만 R 로 바꾸거나 R 에서 다른 액트로 바꾼 경우도 여기서 함께 정리된다.)
    const spot = rec.act === 'R' && rec.posX != null && rec.posY != null
      ? pkSpotNear({ x: rec.posX, y: rec.posY })
      : null
    if (spot) {
      rec.posX = spot.x
      rec.posY = spot.y
      rec.area = Number(areaFromPos(spot))
      rec.isPk = true
    } else if (rec.isPk) {
      rec.isPk = undefined
    }
    // P|B 처럼 액트가 있는 X/B 레코드의 결과를 지웠으면 'O' 로 되돌린다.
    // 그 결과만 나타내던 짝 레코드(act 없음)는 건드리지 않는다 — 필요하면 직접 보고 삭제한다.
    if (editResClearable.value && !editRes.value && (rec.res === 'X' || rec.res === 'B')) {
      rec.res = 'O'
    } else if (editRes.value && (rec.res === 'X' || rec.res === 'B')) {
      rec.res = editRes.value
      const paired = records.value.find(r => r.id === editPairedId.value)
      if (paired) {
        paired.res = editRes.value
        markEdited(paired)
      }
    }
    // 액트 없는 X/B 레코드에 액트를 골랐으면 그 액트의 진행중(res 'O') 레코드로 바꾼다.
    // 슛으로 바꾸고 골대 결과(GOAL/GB/L 등)까지 이미 찍었다면 그 결과를 유지한다.
    if (editActConvertible.value && editAct.value && !editRes.value) {
      if (rec.res === 'X' || rec.res === 'B') rec.res = 'O'
      rec.isShot = editAct.value === 'S' || editAct.value === 'H' || editAct.value === 'R'
      // 이 X/B 로 마감됐던 바로 위 짝 액트(예: P|B)는 결과가 사라졌으니, 삭제할 때와 같이 진행중('O')으로 되돌린다.
      const paired = records.value.find(r => r.id === editPairedId.value)
      if (paired && paired.act && (paired.res === 'X' || paired.res === 'B')) {
        paired.res = 'O'
        markEdited(paired)
      }
    }
    // 액트 레코드를 X/B 로 바꾸면 짝 레코드를 만들지 않고, 이 레코드 자체를 액트 없는
    // X/B 단독 레코드로 바꾼다. 슛이었다면 골대 좌표·슛 표시도 같이 지운다.
    if (editResConvertible.value && editRes.value) {
      rec.act = ''
      rec.res = editRes.value
      rec.isShot = false
      rec.shootPosX = undefined
      rec.shootPosY = undefined
      rec.shootDspRange = undefined
      if (pendingShot.value?.id === rec.id) pendingShot.value = null
    }
    // C|B 처럼 액트+결과 기록에서 액트를 해제했으면 이 기록이 X/B 단독 기록이 된다.
    // 짝 결과 기록(act 없음)은 건드리지 않는다 — 필요하면 직접 보고 삭제한다.
    if (editResClearable.value && !rec.act && (rec.res === 'X' || rec.res === 'B')) {
      rec.isShot = false
      rec.shootPosX = undefined
      rec.shootPosY = undefined
      rec.shootDspRange = undefined
    }
    // 자책골(OWN)은 슛 득점에만 붙는다 — 결과·액트를 바꿔 득점 슛이 아니게 되면 같이 지운다.
    if (!editPlayerEligible.value || (rec.playerId === 'OWN' && !canBeOwnGoal(rec))) {
      rec.playerId = undefined
      markRecordPlayerClear(rec.id)
      if (playerPickFor.value === rec.id) playerPickFor.value = null
    }
    // 시간을 바꿨으면 목록도 그 시간 순서에 맞게 다시 정렬한다 — 가장 늦은 시간으로
    // 고치면 맨 아래로, 가장 이른 시간으로 고치면 맨 위로 옮겨간다. didLogic.ts의
    // resolvedOnly() 와 같은 기준(seconds asc, seq asc)으로 정렬해 화면과 판정이 어긋나지 않게 한다.
    records.value.sort((a, b) => (a.seconds - b.seconds) || ((a.seq ?? 0) - (b.seq ?? 0)))
    // 액트 없는 단독 결과 레코드(X/B)를 수정 중이었다면, 고친 시간 기준으로 바로 앞에
    // 오게 된 진행중(res:'O') 액트가 있는지 다시 찾아 그 액트도 이 결과로 마감한다.
    if (!rec.act && (rec.res === 'X' || rec.res === 'B')) {
      closePrecedingOpenAct(records.value, rec.id)
      const recIndex = records.value.findIndex(record => record.id === rec.id)
      const previous = recIndex > 0 ? records.value[recIndex - 1] : null
      if (previous) markRecordDirty(previous.id)
    }
    game.value.records = records.value
    peekId.value = rec.id
    // Keep the edited row visible while the live clock resumes from the
    // current match time. Completed-half correction still uses its fixed time.
    historyPinned.value = isEditMode
    anchorSeconds.value = isEditMode ? rec.seconds : null
    // 시간을 앞으로 당기면 그 줄은 위쪽(화면 밖)으로 옮겨가서 사라진 것처럼 보인다.
    // 옮겨간 자리로 표를 스크롤해 바로 확인할 수 있게 한다(No 옆 청록색 점과 함께 보인다).
    scrollRowIntoView(rec.id)
  }
  pendingOuterResult.value = null
  pendingOuterScreenPos.value = null
  editingId.value = null
}
async function scrollRowIntoView(id: string) {
  await nextTick()
  const table = tableEl.value
  if (!table || typeof table.querySelector !== 'function') return
  const row = table?.querySelector<HTMLElement>(`[data-row-id="${id}"]`)
  if (!table || !row) return
  // getBoundingClientRect 는 화면 배율(태블릿 맞춤 확대·축소)이 곱해진 값이라 scrollTop 과
  // 단위가 어긋난다. 배율과 무관한 offsetTop(.table 기준)으로 계산하고, 위에 고정된
  // 제목줄(thead)에 가리지 않도록 그 아래 보이는 영역의 가운데에 맞춘다.
  const headH = table.querySelector<HTMLElement>('.thead')?.offsetHeight ?? 0
  const visibleH = table.clientHeight - headH
  table.scrollTop = Math.max(0, row.offsetTop - headH - (visibleH - row.offsetHeight) / 2)
}
function deleteEdit() {
  if (!editingId.value) return
  pendingOuterResult.value = null
  pendingOuterScreenPos.value = null
  const deletedId = editingId.value
  // 액트 없는 X/B 결과 레코드를 지우면, 그 결과로 마감됐던 바로 앞 짝 액트(예: P|X)를
  // 다시 진행중('O')으로 되돌린다 — 결과가 사라졌으니 액트도 아직 끝나지 않은 상태다.
  const deleted = records.value.find(r => r.id === deletedId)
  if (deleted && !deleted.act && (deleted.res === 'X' || deleted.res === 'B')) {
    const paired = records.value.find(r => r.id === findPairedResultRecordId(deleted))
    if (paired) {
      paired.res = 'O'
      markEdited(paired)
    }
  }
  records.value = records.value.filter(r => r.id !== deletedId)
  syncOwnScore()
  saveToStore()
  void removeRecord(game.value, deletedId, deleted?.res === 'GOAL' && (isEditMode ? 'score' : true)).catch(() => false)
  editingId.value = null
}
function cancelEdit() {
  pendingOuterResult.value = null
  pendingOuterScreenPos.value = null
  pendingFramePos.value = null
  editingId.value = null
}

// ---- 잔디 (레거시 APK 이미지 7종과 동일한 조합) ----
// TeamSelection 에서 고른 값을 쿼리로 받는다. 없으면 레거시 기본값 p110
// (패턴1 = 연두 시작, 10줄)을 쓴다.
const queryGrass = Number(route.query.grass)
const queryLines = Number(route.query.lines)
const grassPattern = ref<GrassPattern>(
  [0, 1, 2].includes(queryGrass) ? (queryGrass as GrassPattern) : 1
)
const grassLines = ref<GrassLines>(
  [9, 10, 11].includes(queryLines) ? (queryLines as GrassLines) : 10
)
const grassOpen = ref(false)
const grassError = ref('')
// 이 경기에서 따로 바꾼 잔디(matches.grassSurface)가 있으면 그걸, 없으면 구장 기본값을 쓴다.
const grassOverridden = ref(false)
const grassSaving = ref(false)
function applyGrass(pattern: GrassPattern, lines: GrassLines) {
  grassPattern.value = pattern
  grassLines.value = lines
  game.value.grassPattern = pattern
  game.value.grassLines = lines
}
async function loadStadiumGrass() {
  const gmId = game.value.matchId
  if (!gmId) return
  try {
    const { $db } = useNuxtApp()
    const match = (await getDoc(doc($db, 'matches', gmId))).data()
    if (disposed || game.value.matchId !== gmId) return
    const override = matchGrassOverride(match)
    grassOverridden.value = !!override
    const stadiumId = override ? '' : game.value.matchSnapshot?.stadiumId || match?.stadiumId
    const setting = override ?? (stadiumId ? stadiumGrass((await getDoc(doc($db, 'stadiums', stadiumId))).data()?.surface) : null)
    if (disposed || game.value.matchId !== gmId || grassSaving.value) return
    if (setting) applyGrass(setting.pattern, setting.lines)
  } catch { grassError.value = '잔디 설정을 불러오지 못했습니다.' }
}
// 이 경기 한정으로 저장한다. 구장 기본값(stadiums.surface)은 건드리지 않는다.
async function setMatchGrass(pattern: GrassPattern, lines: GrassLines) {
  const gmId = game.value.matchId
  if (!gmId || grassSaving.value) return
  const previous = { pattern: grassPattern.value, lines: grassLines.value, overridden: grassOverridden.value }
  applyGrass(pattern, lines)
  grassSaving.value = true
  grassError.value = ''
  try {
    const { $db, $auth } = useNuxtApp()
    await updateDoc(doc($db, 'matches', gmId), {
      grassSurface: stadiumGrassCode(pattern, lines),
      grassSurfaceBy: $auth.currentUser?.uid ?? '',
      grassSurfaceAt: Timestamp.now(),
    })
    grassOverridden.value = true
  } catch {
    if (!disposed && game.value.matchId === gmId) {
      applyGrass(previous.pattern, previous.lines)
      grassOverridden.value = previous.overridden
      grassError.value = '잔디를 저장하지 못했습니다.'
    }
  } finally { grassSaving.value = false }
}
async function resetMatchGrass() {
  const gmId = game.value.matchId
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
function toggleGrass() {
  grassOpen.value = !grassOpen.value
  // 다른 분석관이 바꿨을 수 있으니 열 때마다 최신 값을 다시 읽는다.
  if (grassOpen.value) void loadStadiumGrass()
}
// 잔디 팝업은 확인 버튼 말고 바깥 아무 곳을 눌러도 닫힌다(잔디 아이콘 자체는 토글이라 제외).
const grassWrapRef = ref<HTMLElement | null>(null)
function closeGrassOnOutside(e: PointerEvent) {
  if (grassOpen.value && grassWrapRef.value && !grassWrapRef.value.contains(e.target as Node)) grassOpen.value = false
}
onMounted(() => document.addEventListener('pointerdown', closeGrassOnOutside))
onUnmounted(() => document.removeEventListener('pointerdown', closeGrassOnOutside))
const grassBg = computed(() => grassBackground(grassPattern.value, grassLines.value))
// 잔디 설정은 배경 무늬만 바꾼다. 경기장 라인은 아래 CSS의 고정 규격을 유지한다.
const pitchStyle = computed(() => ({
  background: grassBg.value,
}))

// 좌우 반전: 경기장·기록표(left)와 액트 입력판(right)의 화면 위치를 통째로 바꾼다.
// 팝업에서 고른 값은 "확인"을 눌러야 실제로 적용된다.
const sizeUp = ref(false)
const sizeGoalDismissed = ref(false)
const mirrorOpen = ref(false)
const pendingMirrored = ref(game.value.mirrored)
function openMirrorPopup() {
  if (mirrorOpen.value) {
    mirrorOpen.value = false
    return
  }
  pendingMirrored.value = game.value.mirrored
  mirrorOpen.value = true
}
function confirmMirror() {
  game.value.mirrored = pendingMirrored.value
  mirrorOpen.value = false
}
// 반전 팝업도 잔디 팝업처럼 바깥을 누르면 적용 없이 닫힌다(아이콘은 래퍼 안이라 제외).
const mirrorWrapRef = ref<HTMLElement | null>(null)
function closeMirrorOnOutside(e: PointerEvent) {
  if (mirrorOpen.value && mirrorWrapRef.value && !mirrorWrapRef.value.contains(e.target as Node)) mirrorOpen.value = false
}
onMounted(() => document.addEventListener('pointerdown', closeMirrorOnOutside))
onUnmounted(() => document.removeEventListener('pointerdown', closeMirrorOnOutside))

const pendingPos = ref<{ x: number; y: number } | null>(null)
// 액트/결과로 확정된 직전 위치. 다음 위치를 찍기 전까지 경기장에 점을 남겨 둔다.
const lastInputPos = ref<{ id: string; x: number; y: number } | null>(null)
// 슛(S/H/R)도 C/P/K/F 와 동일하게 버튼을 누르는 즉시 실제 레코드를 만든다(res:'O').
// 골 존 결과가 나오기 전까지는 그 레코드의 id 만 여기 들고 있다가, 결과가 정해지면
// applyResult() 로 같은 레코드의 res 를 덮어쓴다 — 새 레코드를 만들지 않는다.
interface PendingShot {
  id: string
  act: Exclude<ActCode, ''>
  seconds: number
  area: number
  posX?: number
  posY?: number
}
const pendingShot = ref<PendingShot | null>(null)

// rows.length 를 봐야 한다 — 가안(draft) 행은 records 에 아직 안 들어가서
// visibleRecords.length 만 보면 경기장을 찍은 직후(액트를 고르기 전)엔 스크롤이 안 따라간다.
// (rows 가 pendingPos/pendingShot 을 참조하므로, 이 둘이 선언된 뒤에 watch 를 걸어야 한다.)
watch(() => rows.value.length, async (len, prevLen) => {
  // 구간을 고르는 중에는 새 기록이 들어와도 표를 움직이지 않는다.
  if (historyPinned.value || peekId.value || editingId.value || playerPickFor.value || rangeMode.value) return
  // 삭제 등으로 줄어들 때는 스크롤을 그대로 둔다 — 중간 기록(예: 417번)을 지웠는데
  // 맨 아래(마지막 기록)로 튀어 내려가지 않고 지운 자리를 계속 보여주도록.
  if (len < prevLen) return
  // 수정 화면에서는 기록을 중간에 끼워 넣으므로 맨 아래로 내리지 않고, 지금 입력 중인
  // 가안 행이나 방금 넣은 기록이 있는 자리를 보여준다.
  if (isEditMode) {
    if (!editingId.value && pendingPos.value) void scrollRowIntoView('__draft__')
    else if (lastInsertedId.value) void scrollRowIntoView(lastInsertedId.value)
    return
  }
  await nextTick()
  if (historyPinned.value || peekId.value || editingId.value || playerPickFor.value || rangeMode.value) return
  if (tableEl.value) tableEl.value.scrollTop = tableEl.value.scrollHeight
})

const playerPickFor = ref<string | null>(null) // 선수 입력창을 띄운 레코드
// Preview disagreement never mutates persisted input. The server may change
// only the DAP/E-Player display; a recorder explicitly corrects any player.
const pickedPlayerId = ref<string | null>(null)

// 선수 선택창도 TeamSelection에서 확정한 포메이션 좌표를 그대로 쓴다.
// 예전 고정 LINEUP_SLOTS를 쓰면 4-3-3으로 세팅해도 별도 모양으로 다시 배치되는 문제가 있었다.
const FORMATION_LINEUP_SLOTS: Record<string, { x: number; y: number }[]> = Object.fromEntries(
  Object.entries(FORMATIONS).map(([key, formation]) => [key, formation.slots]),
)
const GK_LINEUP_SLOT = GK_SLOT
const FALLBACK_LINEUP_SLOTS = [
  { x: 50, y: 8 },
  { x: 20, y: 26 }, { x: 50, y: 26 }, { x: 80, y: 26 },
  { x: 33, y: 45 }, { x: 67, y: 45 },
  { x: 14, y: 64 }, { x: 38, y: 64 }, { x: 62, y: 64 }, { x: 86, y: 64 },
]
const lineup = computed(() => {
  const formationSlots = FORMATION_LINEUP_SLOTS[game.value.formationKey] ?? FALLBACK_LINEUP_SLOTS
  const assigned = Object.entries(game.value.assigned)
    .filter(([slot]) => slot === 'gk' || slot.startsWith('o'))
    .sort(([left], [right]) => {
      if (left === 'gk') return 1
      if (right === 'gk') return -1
      return Number(left.slice(1)) - Number(right.slice(1))
    })
    .map(([slot, playerId]) => {
      const player = squad.value.find(item => item.playerId === playerId)
      const position = slot === 'gk' ? GK_LINEUP_SLOT : formationSlots[Number(slot.slice(1))]
      return player && position ? { ...player, slot: position } : null
    })
    .filter((player): player is MatchSquadPlayer & { slot: { x: number; y: number } } => Boolean(player))
  if (assigned.length) return assigned

  // 초기 라인업을 아직 배정하지 않은 개발/오프라인 화면의 fallback.
  const byPos = (pos: string, n: number) => squad.value.filter(p => p.pos === pos).slice(0, n)
  const mf = byPos('MF', 5)
  const ordered: MatchSquadPlayer[] = [
    ...byPos('FW', 1), ...mf.slice(0, 3), ...mf.slice(3, 5), ...byPos('DF', 4),
  ]
  const fallback = ordered.map((p, i) => ({ ...p, slot: formationSlots[i] ?? { x: 50, y: 50 } }))
  const gk = byPos('GK', 1)[0]
  return gk ? [...fallback, { ...gk, slot: GK_LINEUP_SLOT }] : fallback
})

// 필드 선수 영역은 줄 수로 높이를, 각 줄의 인원수로 폭을 균등 분할한다.
// 골키퍼와 Reset·Submit 토글은 별도 줄에 둬 터치 영역이 겹치지 않게 한다.
const outfieldPickAreas = computed(() => {
  const players = pickDisplayLineup.value.filter(p => p.slot !== GK_LINEUP_SLOT)
  return formationPickAreas(players.map(p => p.slot)).map(area => ({ ...area, player: players[area.index]! }))
})
const pickGoalkeeper = computed(() => pickDisplayLineup.value.find(p => p.slot === GK_LINEUP_SLOT))

const subKey = (s: SubRecord) => (HALF_ORDER[s.half] ?? 0) * 100000 + s.seconds
// 선수선택 창의 경기장 배치는 "그 기록 시각" 기준이다. 수정 화면에서 02:37 기록을 고르는데
// 02:58 에 나간 선수가 교체 OUT 줄로 밀려나 있으면 안 되므로, 기록 시각 이후(같은 시각 포함)의
// 교체는 뒤에서부터 되돌려 나간 선수를 원래 자리에 둔다.
const pickLineup = computed(() => {
  const recordKey = pickRecordKey.value
  if (recordKey === null) return lineup.value
  const field = lineup.value.map(p => ({ ...p }))
  for (const s of [...game.value.subs].reverse()) {
    if (subKey(s) < recordKey) continue
    const idx = field.findIndex(p => p.playerId === s.inPlayer)
    const outPlayer = squad.value.find(p => p.playerId === s.outPlayer)
    if (idx >= 0 && outPlayer) field[idx] = { ...outPlayer, slot: field[idx]!.slot }
  }
  return field
})
// 선수 선택: 경기장 위 11명 외에 교체 기록에 나오는 선수도 고를 수 있어야 한다.
// 배치가 기록 시각 기준이라, 아직 안 들어온(뒤 시각 교체의 IN) 선수는 보이지 않는다.
// 교체와 같은 시각의 기록은 어느 쪽인지 알 수 없으므로 IN 선수도 함께 띄운다.
const subPickPlayers = computed(() => {
  const onField = new Set(pickLineup.value.map(p => p.playerId))
  const recordKey = pickRecordKey.value
  const tags = new Map<string, 'IN' | 'OUT'>()
  for (const s of game.value.subs) {
    if (!onField.has(s.inPlayer) && (recordKey === null || subKey(s) <= recordKey)) tags.set(s.inPlayer, 'IN')
    if (!onField.has(s.outPlayer)) tags.set(s.outPlayer, 'OUT')
  }
  return [...tags]
    .map(([playerId, tag]) => {
      const player = squad.value.find(p => p.playerId === playerId)
      return player ? { ...player, tag } : null
    })
    .filter((p): p is MatchSquadPlayer & { tag: 'IN' | 'OUT' } => Boolean(p))
    .sort((a, b) => Number(a.no) - Number(b.no))
})
// 교체 IN 보기: 경기장 배치와 아래 줄을 뒤집는다. 기록 시각 전에 교체가 있었던 자리에는
// 원래(나간) 선수를 Out 표시·비활성으로 두고, 들어온 선수는 아래 "교체 IN" 줄에서 고른다.
const pickSwapView = ref(false)
const pickSubApplied = (s: SubRecord) => pickRecordKey.value === null || subKey(s) < pickRecordKey.value
const pickDisplayLineup = computed(() => {
  const lineupAtTime = pickLineup.value
  if (!pickSwapView.value) return lineupAtTime.map(p => ({ ...p, out: false }))
  const applied = game.value.subs.filter(pickSubApplied)
  return lineupAtTime.map(p => {
    // 들어온 선수 → 그 자리의 처음 선수까지 교체 사슬을 거꾸로 따라간다.
    let originId = p.playerId
    for (let guard = 0; guard < applied.length; guard++) {
      const sub = applied.find(s => s.inPlayer === originId)
      if (!sub) break
      originId = sub.outPlayer
    }
    if (originId === p.playerId) return { ...p, out: false }
    const origin = squad.value.find(item => item.playerId === originId)
    return origin ? { ...origin, slot: p.slot, out: true } : { ...p, out: false }
  })
})
const pickSubInPlayers = computed(() => {
  const recordKey = pickRecordKey.value
  const ids = new Set(game.value.subs
    .filter(s => recordKey === null || subKey(s) <= recordKey)
    .map(s => s.inPlayer))
  return [...ids]
    .map(id => squad.value.find(p => p.playerId === id))
    .filter((p): p is MatchSquadPlayer => Boolean(p))
    .map(p => ({ ...p, tag: 'IN' as const }))
    .sort((a, b) => Number(a.no) - Number(b.no))
})
const pickRowPlayers = computed(() => pickSwapView.value ? pickSubInPlayers.value : subPickPlayers.value)
// 선수 선택창 표시용: 교체로 들어온 선수(In)와 카드(경고/퇴장). 퇴장은 레드 1장 또는 경고 2장.
const pickSubbedIn = computed(() => new Set(game.value.subs.map(s => s.inPlayer)))
const pickCardsByPlayer = computed(() => groupCardsByPlayer(game.value.cards))
function pickCardMark(playerId: string): 'r' | 'y' | null {
  const cards = pickCardsByPlayer.value.get(playerId)
  if (!cards?.length) return null
  return isSentOff(cards) ? 'r' : 'y'
}
// 기록 시각보다 먼저 교체로 나간 선수는 그 기록의 주인이 될 수 없다 — 목록엔 보이되 회색·비활성.
// 교체 전 시각의 기록을 넣거나 고칠 때는 아직 뛰던 중이므로 그대로 고를 수 있다.
const pickRecordKey = computed(() => {
  const rec = records.value.find(r => r.id === playerPickFor.value)
  return rec ? (HALF_ORDER[rec.half ?? 'H1'] ?? 0) * 100000 + rec.seconds : null
})
const pickOutKeyByPlayer = computed(() =>
  new Map(game.value.subs.map(s => [s.outPlayer, (HALF_ORDER[s.half] ?? 0) * 100000 + s.seconds]))
)
// 슛으로 찍은 득점이면 교체 OUT 줄에 OWN(자책골) 버튼을 띄운다.
// OWN 득점은 스코어엔 들어가지만 SHOT·SSR 에는 세지 않는다(didLogic isOwnGoalRecord).
const pickOwnGoalAllowed = computed(() => {
  const rec = records.value.find(r => r.id === playerPickFor.value)
  return !!rec && canBeOwnGoal(rec)
})
function isPickGone(playerId: string) {
  const recordKey = pickRecordKey.value
  const outKey = pickOutKeyByPlayer.value.get(playerId)
  return recordKey !== null && outKey !== undefined && recordKey > outKey
}

// ---------------------------------------------------------------------------
// 선수 교체 — 상단 ⇄ 아이콘으로 연다.
// TeamSelection 의 교체 화면과 같은 일을 하지만, 이쪽은 시계가 도는 중이라
// "몇 분에 교체했는지"(half + seconds)를 함께 남긴다는 점이 다르다.
// 명단의 출처는 game.assigned — TeamSelection 에서 배치한 그 값이다.
// (위 LINEUP_SLOTS/lineup 은 경기장에 아이콘을 뿌리기 위한 임시 표시용이라 여기선 안 쓴다)
// ---------------------------------------------------------------------------
const subOpen = ref(false)
const cardOpen = ref(false)
const cardPlayer = ref<string | null>(null)
const cardType = ref<'Y' | 'R'>('Y')
// 아직 Submit 안 한 카드 초안. 패널이 어떤 경로로 닫히든(Cancel, 토글로 닫기, 교체
// 패널로 전환) resetCardDraft() 를 거쳐 반드시 비워야 한다 — 안 비우면 제출도 안 한
// 카드가 cardByPlayer(→ isSentOff → onFieldSlots)에 계속 반영되어, 확정되지 않은
// 퇴장 처리 때문에 선수가 그라운드/벤치 목록에서 사라진 채로 남는다.
const cardQueue = ref<CardRecord[]>([])
const cardByPlayer = computed(() => groupCardsByPlayer(game.value.cards, cardQueue.value))
// 히스토리에서 "경고 · 퇴장"으로 같이 보여줄 두 번째 경고 카드들
const secondYellows = computed(() => secondYellowCards([...game.value.cards, ...cardQueue.value]))
// 히스토리 표는 입력 순서가 아니라 시간순(half → seconds)으로 보여준다 — 뒤늦게 앞선 시각의
// 카드를 입력하거나 수정으로 시각을 바꿔도 제자리에 끼어 보이게. 수정/삭제는 원래 배열의
// index 로 동작하므로 queue 여부와 index 를 함께 들고 다닌다. 같은 시각이면 입력 순서 유지.
const cardHistory = computed(() => {
  const key = (c: CardRecord) => (HALF_ORDER[c.half] ?? 0) * 100000 + c.seconds
  return [
    ...game.value.cards.map((c, index) => ({ c, queue: false, index })),
    ...cardQueue.value.map((c, index) => ({ c, queue: true, index })),
  ].map((row, order) => ({ ...row, order }))
    .sort((a, b) => key(a.c) - key(b.c) || a.order - b.order)
})
/** 카드 패널을 완전히 새로 여는 경우에만 쓰는 초기화. 편집 중이던 큐는 버린다. */
function resetCardDraft() {
  cardPlayer.value = null
  cardQueue.value = []
  cardPlayerEditTarget.value = null
  cardEditSnapshot.value = null
}
function openCardPanel() {
  if (cardOpen.value) {
    // 토글로 닫는 경우 — Cancel 을 누른 것과 동일하게 취급해 미제출 큐를 버린다.
    cardOpen.value = false
    resetCardDraft()
    return
  }
  cardOpen.value = true
  subOpen.value = false
  cardType.value = 'Y'
  resetCardDraft()
}
// 카드 시각은 스테퍼로 미리 정해두는 게 아니라, 실제로 목록에 넣는 이 순간의
// 흘러가는 시계(seconds)값을 그대로 쓴다. 목록 추가는 임시 큐가 아니라 즉시
// 공유 Draft 이벤트를 만든다.
function queueCard() {
  if (cardPlayer.value === null) return false
  const card: CardRecord = {
    id: crypto.randomUUID(), half: halfCode.value, seconds: clockSeconds.value,
    player: cardPlayer.value, card: cardType.value,
  }
  cardPlayer.value = null
  game.value.cards.push(card)
  // "목록 추가" is the card commit action. It uses the same ordered event
  // path as substitutions and never waits for a reactive watcher.
  void persistCards()
  return true
}
function cancelCards() { cardOpen.value = false; resetCardDraft() }
function removeQueuedCard(index: number) { cardQueue.value.splice(index, 1) }
function removeCard(index: number) {
  game.value.cards.splice(index, 1)
  void persistCards()
}

// 카드 히스토리 행의 "수정" 버튼을 누르면 새 창 없이, 이미 떠 있는 선수 목록/시각 스테퍼가
// 그 카드의 값으로 채워지고 — 거기서 선수를 다시 고르거나 시각을 바꾸면 바로 반영된다.
// 원래 값은 스냅샷으로 들고 있다가, "적용"이면 버리고 "취소"면 되돌린다.
const cardPlayerEditTarget = ref<{ queue: boolean; index: number } | null>(null)
const cardEditSnapshot = ref<{ player: string; seconds: number } | null>(null)
const cardMinute = ref(0)
const cardSecond = ref(0)
function openCardPlayerEdit(queue: boolean, index: number) {
  // 다른 행의 "수정"을 누르면, 지금 열려 있던 편집은 "취소"를 누른 것처럼 원래 값으로
  // 되돌리고 곧바로 새 대상 편집으로 넘어간다 — 잘못 누른 행을 고치려고 취소를 따로 누를 필요가 없다.
  if (cardPlayerEditTarget.value) cancelCardPlayerEdit()
  cardPlayerEditTarget.value = { queue, index }
  const rec = (queue ? cardQueue.value : game.value.cards)[index]
  if (rec) {
    cardMinute.value = Math.floor(rec.seconds / 60)
    cardSecond.value = rec.seconds % 60
    cardEditSnapshot.value = { player: rec.player, seconds: rec.seconds }
  }
}
function applyCardPlayerEdit() {
  const target = cardPlayerEditTarget.value
  cardPlayerEditTarget.value = null
  cardEditSnapshot.value = null
  if (target && !target.queue) void persistCards()
}
function cancelCardPlayerEdit() {
  const target = cardPlayerEditTarget.value
  const snap = cardEditSnapshot.value
  if (target && snap) {
    const rec = (target.queue ? cardQueue.value : game.value.cards)[target.index]
    if (rec) { rec.player = snap.player; rec.seconds = snap.seconds }
  }
  cardPlayerEditTarget.value = null
  cardEditSnapshot.value = null
}
function deleteCardPlayerEdit() {
  const target = cardPlayerEditTarget.value
  if (target) { if (target.queue) removeQueuedCard(target.index); else removeCard(target.index) }
  cardPlayerEditTarget.value = null
  cardEditSnapshot.value = null
}
const cardEditingRecord = computed(() => {
  const target = cardPlayerEditTarget.value
  if (!target) return null
  const list = target.queue ? cardQueue.value : game.value.cards
  return list[target.index] ?? null
})
// 수정 중일 때는 이 스테퍼가 새 카드 초안이 아니라 그 카드의 실제 시각을 가리키므로,
// 바뀔 때마다 바로 레코드에 반영한다(선수 선택과 마찬가지로 즉시 적용 방식).
function applyCardTimeIfEditing() {
  const target = cardPlayerEditTarget.value
  if (!target) return
  const rec = (target.queue ? cardQueue.value : game.value.cards)[target.index]
  if (rec) rec.seconds = cardMinute.value * 60 + cardSecond.value
}
function bumpCardMinute(d: number) { cardMinute.value = Math.max(0, cardMinute.value + d); applyCardTimeIfEditing() }
function bumpCardSecond(delta: number) {
  const elapsed = Math.max(0, cardMinute.value * 60 + cardSecond.value + delta)
  cardMinute.value = Math.floor(elapsed / 60)
  cardSecond.value = elapsed % 60
  applyCardTimeIfEditing()
}
// 선수 목록에서 하이라이트할 대상 — 수정 중이면 그 카드의 현재 선수, 아니면 새 카드 입력 중인 선수.
const cardHighlightPlayer = computed(() => cardPlayerEditTarget.value ? cardEditingRecord.value?.player ?? null : cardPlayer.value)
// 상단 경고/퇴장 토글도 마찬가지 — 수정 중이면 그 카드의 실제 종류를 보여주고, 눌렀을 때도
// 새 카드 초안이 아니라 그 카드 자체를 즉시 바꾼다.
const cardTypeDisplay = computed(() => cardPlayerEditTarget.value ? cardEditingRecord.value?.card ?? cardType.value : cardType.value)
function setCardType(t: 'Y' | 'R') {
  const target = cardPlayerEditTarget.value
  if (!target) { cardType.value = t; return }
  const rec = (target.queue ? cardQueue.value : game.value.cards)[target.index]
  if (rec) {
    rec.card = t
    if (!target.queue) void persistCards()
  }
}
function selectCardPlayer(playerId: string) {
  const target = cardPlayerEditTarget.value
  if (!target) { cardPlayer.value = playerId; return }
  const list = target.queue ? cardQueue.value : game.value.cards
  const rec = list[target.index]
  if (rec) rec.player = playerId
  // 선수를 고르면 그걸로 끝 — 바로 적용하고 수정 모드를 닫는다.
  applyCardPlayerEdit()
}
const subOutSlot = ref<string | null>(null)
const subInSlot = ref<string | null>(null)
// 교체 시각 — 패널을 열면 지금 시계 값으로 채워주지만, 실제로 몇 분에 있었던 교체인지
// 다를 수 있어서(예: 뒤늦게 입력하는 경우) 고칠 수 있어야 한다. 태블릿에서 쓰는 화면이라
// 키보드로 숫자 입력하는 대신, 상단 -3/-1/+1/+3 시계 조정과 같은 방식(버튼 탭)으로 만든다.
const subMinute = ref(0)
const subSecond = ref(0)
const subTotalSeconds = computed(() => subMinute.value * 60 + subSecond.value)
// 새 교체를 입력하는 동안에는 교체 시각이 상단 경기 시계를 그대로 따라간다.
// -/+ 로 직접 고치거나 기존 교체를 수정 중일 때만 멈춘다.
const subTimeFollowsClock = ref(true)
function syncSubTimeToClock() {
  subTimeFollowsClock.value = true
  subMinute.value = Math.floor(seconds.value / 60)
  subSecond.value = seconds.value % 60
}
watch(seconds, () => {
  if (subOpen.value && subTimeFollowsClock.value && editingSubIndex.value === null) syncSubTimeToClock()
})
function bumpSubMinute(delta: number) {
  subTimeFollowsClock.value = false
  subMinute.value = Math.max(0, subMinute.value + delta)
}
function bumpSubSecond(delta: number) {
  subTimeFollowsClock.value = false
  const elapsed = Math.max(0, subTotalSeconds.value + delta)
  subMinute.value = Math.floor(elapsed / 60)
  subSecond.value = elapsed % 60
}

/** 슬롯 id → 그 자리에 있는 선수. 배치가 없으면 null */
function playerAtSlot(slotId: string): MatchSquadPlayer | null {
  const playerId = game.value.assigned[slotId]
  return playerId === undefined ? null : squad.value.find(player => player.playerId === playerId) ?? null
}

/** 'gk' + 'o0..oN' = 그라운드에 있는 선수, 'b0..bN' = 벤치 */
const fieldSlotsRaw = computed(() =>
  Object.keys(game.value.assigned)
    .filter(id => id === 'gk' || id.startsWith('o'))
    .sort((a, b) => (a === 'gk' ? -1 : b === 'gk' ? 1 : Number(a.slice(1)) - Number(b.slice(1))))
    .map(id => ({ id, p: playerAtSlot(id) }))
    .filter(s => s.p)
)
// 명시적 퇴장(R) 카드뿐 아니라, 경고(Y) 카드를 두 장 받아 경고 누적으로 퇴장된 경우도
// 더는 뛸 수 없다 (utils/card.ts 의 isSentOff — 판정에만 쓰고 카드 종류는 건드리지 않는다).
function isPlayerSentOff(playerId: string) {
  return isSentOff(cardByPlayer.value.get(playerId) ?? [])
}
const onFieldSlots = computed(() => fieldSlotsRaw.value.filter(s => !isPlayerSentOff(game.value.assigned[s.id]!)))
const benchSlots = computed(() =>
  Object.keys(game.value.assigned)
    .filter(id => id.startsWith('b'))
    .sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)))
    .map(id => ({ id, p: playerAtSlot(id) }))
    .filter(s => s.p)
)
// 카드는 필드 위 11명뿐 아니라 후보 선수에게도 매길 수 있어야 한다(경고 누적 관리 등).
// 선발/후보로 나누고 각각 등번호 순으로 정렬해서 보여준다 — 슬롯 순서 그대로면 뒤섞여 보인다.
const byNo = <T extends { p: MatchSquadPlayer | null }>(list: T[]) =>
  [...list].sort((a, b) => Number(a.p!.no) - Number(b.p!.no))
// 이미 퇴장 처리된(명시적 R, 또는 경고 누적) 선수는 새로 카드를 줄 수 없어 목록에서 빠지지만,
// 지금 그 선수의 카드를 "수정" 중이라면(utils/card.ts 의 canPickForCard 예외) 목록에 남아
// 있어야 한다 — 그래야 경고 카드를 고치다가 취소 없이 바로 다른 선수의 퇴장 카드도 이어서 고칠 수 있다.
const cardStarterSlots = computed(() =>
  byNo(fieldSlotsRaw.value.filter(s => canPickForCard(game.value.assigned[s.id]!, cardByPlayer.value, cardHighlightPlayer.value)))
)
const cardSubSlots = computed(() =>
  byNo(benchSlots.value.filter(s => canPickForCard(game.value.assigned[s.id]!, cardByPlayer.value, cardHighlightPlayer.value)))
)

// 선수교체 패널의 OUT/IN 목록도 카드 목록과 마찬가지로 등번호 순으로 보여준다.
const subOutSlots = computed(() => byNo(onFieldSlots.value))
const subInSlots = computed(() => byNo(benchSlots.value))

/** 한 번 빠진 선수는 다시 못 들어온다(축구 규칙) — 벤치에 있어도 고를 수 없게 막는다 */
// 교체를 "수정" 중이면 배치가 그 교체 직전 시점으로 되돌려져 있으므로, 표시도 그 시점 기준이다 —
// 그때까지(앞 교체) 빠진 선수만 "교체됨"이고, 뒤에서 교체되는 선수는 아직 평범한 선발/후보로 보인다.
// 뒤 교체와 겹치는 선택은 적용할 때(submitSub) 막는다.
const subbedOutPlayers = computed(() => {
  const index = editingSubIndex.value
  const list = index === null ? game.value.subs : game.value.subs.slice(0, index)
  return new Set(list.map(s => s.outPlayer))
})
function isSubbedOut(slotId: string) {
  const playerId = game.value.assigned[slotId]
  return playerId !== undefined && subbedOutPlayers.value.has(playerId)
}
/** 후보에서 교체로 들어온 선수 — "In" 표시만 하고, 다시 교체(OUT)될 수 있으므로 막지 않는다. 기준 시점은 subbedOutPlayers 와 같다. */
const subbedInPlayers = computed(() => {
  const index = editingSubIndex.value
  const list = index === null ? game.value.subs : game.value.subs.slice(0, index)
  return new Set(list.map(s => s.inPlayer))
})
function isSubbedIn(slotId: string) {
  const playerId = game.value.assigned[slotId]
  return playerId !== undefined && subbedInPlayers.value.has(playerId)
}

const canSubmitSub = computed(() => subOutSlot.value !== null && subInSlot.value !== null)
// 교체 기록을 "수정" 중이면 그 인덱스를 들고 있는다 — null 이면 새 교체를 추가하는 중.
// 수정 중에도 game.subs 에서 지우지 않아서 목록에 계속 보인다.
const editingSubIndex = ref<number | null>(null)
const subRecordHalf = computed(() => editingSubIndex.value === null
  ? halfCode.value : game.value.subs[editingSubIndex.value]?.half ?? halfCode.value)

// 수정 중에는 ⇄ 버튼 자리에 적용 버튼이 있어서, 적용을 연달아 누르면 수정이 닫히자마자 나타난
// ⇄ 버튼까지 눌린다. 수정(기록·카드·교체)이 끝난 직후 잠깐은 ⇄ 버튼 터치를 무시한다.
// SIZE-UP 버튼도 같은 줄에 있어서 같은 잠금을 쓴다.
const MIRROR_LOCK_MS = 800
const mirrorLocked = ref(false)
let mirrorLockTimer: ReturnType<typeof setTimeout> | undefined
watch(
  () => !!editingId.value || !!cardPlayerEditTarget.value || editingSubIndex.value !== null,
  (editing, wasEditing) => {
    if (editing || !wasEditing) return
    mirrorLocked.value = true
    clearTimeout(mirrorLockTimer)
    mirrorLockTimer = setTimeout(() => { mirrorLocked.value = false }, MIRROR_LOCK_MS)
  },
)
onBeforeUnmount(() => clearTimeout(mirrorLockTimer))

/** outPlayer·inPlayer 가 지금 있는 자리를 맞바꾼다. 같은 쌍으로 두 번 부르면 원래대로 돌아온다. */
function swapPlayers(outPlayer: string, inPlayer: string) {
  const entries = Object.entries(game.value.assigned)
  const outSlot = entries.find(([, idx]) => idx === outPlayer)?.[0]
  const inSlot = entries.find(([, idx]) => idx === inPlayer)?.[0]
  if (outSlot && inSlot) {
    game.value.assigned = { ...game.value.assigned, [outSlot]: inPlayer, [inSlot]: outPlayer }
  }
}

// 교체는 앞 교체 위에 쌓인다(예: 화이트→모스케라 뒤에 모스케라→살리바). 중간 교체 하나만 swap 해서
// 되돌리면 배치가 꼬이므로, 뒤에서부터 from 번째까지 차례로 되돌리고(revert) 앞에서부터 다시 적용한다(apply).
function revertSubsFrom(list: SubRecord[], from: number) {
  list.slice(from).reverse().forEach(s => swapPlayers(s.outPlayer, s.inPlayer))
}
function applySubsFrom(list: SubRecord[], from: number) {
  list.slice(from).forEach(s => swapPlayers(s.outPlayer, s.inPlayer))
}


function openSubPanel() {
  // 이미 열려 있으면 아이콘을 다시 누른 것을 Close 와 동일하게 처리한다.
  // 수정 중이라면 closeSubPanel 이 되돌려 둔 배치를 원래 상태로 복원한다.
  if (subOpen.value) {
    closeSubPanel()
    return
  }
  // 카드 패널이 열려 있었다면 강제로 닫는다 — Cancel 과 동일하게 미제출 큐도 버린다.
  if (cardOpen.value) { cardOpen.value = false; resetCardDraft() }
  subOutSlot.value = null
  subInSlot.value = null
  syncSubTimeToClock()
  editingSubIndex.value = null
  subOpen.value = true
}
/** 수정 중이던 교체를 Submit 없이 그냥 닫으면, editSub 에서 되돌려 둔 배치를 원래대로 되돌린다. */
function closeSubPanel() {
  const index = editingSubIndex.value
  if (index !== null) {
    applySubsFrom(game.value.subs, index)
    editingSubIndex.value = null
  }
  subOpen.value = false
}

/** 교체 수정만 그만둔다 — 되돌려 둔 배치를 원래대로 돌리고, 패널은 열어 둔 채 새 교체 입력 상태로 돌아간다. */
function cancelEditSub() {
  const index = editingSubIndex.value
  if (index === null) return
  applySubsFrom(game.value.subs, index)
  editingSubIndex.value = null
  subOutSlot.value = null
  subInSlot.value = null
  syncSubTimeToClock()
}

// 한 교체를 수정하는 중에 히스토리의 다른 교체 줄(버튼 포함)을 누르면 수정만 취소한다.
// 곧바로 다른 교체를 수정/삭제하면 되돌려 둔 배치가 꼬이므로, 한 번 더 눌러야 실행된다.
function onSubHistRowClick(index: number) {
  if (editingSubIndex.value !== null && editingSubIndex.value !== index) cancelEditSub()
}
function onSubHistAction(action: () => void) {
  if (editingSubIndex.value !== null) { cancelEditSub(); return }
  action()
}

function pickSubOut(slotId: string) {
  subOutSlot.value = subOutSlot.value === slotId ? null : slotId
}
function pickSubIn(slotId: string) {
  if (isSubbedOut(slotId)) return // 이미 교체돼 나간 선수는 재투입 불가
  subInSlot.value = subInSlot.value === slotId ? null : slotId
}

/** half 순서(H1<H2<H3<H4) → 초 순으로 정렬 위치를 찾아 끼워 넣는다.
 *  시각을 나중에 고쳐서 앞선 시점으로 넣어도, 이력표엔 항상 시간순으로 보여야 한다. */
const HALF_ORDER: Record<string, number> = { H1: 1, H2: 2, H3: 3, H4: 4 }
function insertSubSorted(list: SubRecord[], sub: SubRecord): SubRecord[] {
  const key = (s: SubRecord) => HALF_ORDER[s.half] * 100000 + s.seconds
  const next = [...list]
  let i = 0
  while (i < next.length && key(next[i]) <= key(sub)) i++
  next.splice(i, 0, sub)
  return next
}

function persistSubstitutionSetup() {
  // 교체 이력은 이벤트 ID 단위로 병합한다. 주·부 분석관 모두 입력할 수 있고,
  // 초기 포메이션/진영 설정과는 별도의 협업 변경이다.
  void syncSetup(game.value, 'substitutions').catch(() => {
    // Keep the locally entered event visible after a transient transport
    // failure; the next successful setup echo clears this guard.
    return false
  })
}

function submitSub() {
  const outSlot = subOutSlot.value
  const inSlot = subInSlot.value
  if (!outSlot || !inSlot) return
  if (outSlot.startsWith('b') || !inSlot.startsWith('b')) return
  const outPlayer = game.value.assigned[outSlot]
  const inPlayer = game.value.assigned[inSlot]
  if (outPlayer === undefined || inPlayer === undefined) return

  const index = editingSubIndex.value
  // 수정할 때는 원래 교체가 있던 half 를 유지한다(지금 보고 있는 half 로 바뀌면 안 된다).
  const recordHalf = subRecordHalf.value
  const record: SubRecord = {
    id: index !== null ? (game.value.subs[index]?.id ?? crypto.randomUUID()) : crypto.randomUUID(),
    half: recordHalf,
    seconds: subTotalSeconds.value,
    outPlayer,
    inPlayer,
  }

  if (index !== null) {
    // 수정 확정. 지금 배치는 index 번째 교체 직전 상태다.
    const original = game.value.subs[index]!
    // IN 선수를 바꿨다면, 원래 IN 선수가 뒤에서 다시 빠지던 재교체(모스케라→살리바)는
    // 그 자리를 이어받은 새 IN 선수가 빠지는 것으로 따라 바꾼다.
    const rest = game.value.subs
      .filter((_, i) => i !== index)
      .map((s, i) => (i >= index && s.outPlayer === original.inPlayer ? { ...s, outPlayer: inPlayer } : s))
    // 한 선수는 한 번만 나가고 한 번만 들어온다 — 다른 교체 기록과 겹치면 뒤 교체를 다시 적용할 때 꼬인다.
    if (rest.some(s => s.outPlayer === outPlayer)) {
      alert(`${playerLabel(outPlayer)} 선수는 다른 교체 기록에서 이미 OUT 됩니다.`)
      return
    }
    if (rest.some(s => s.inPlayer === inPlayer)) {
      alert(`${playerLabel(inPlayer)} 선수는 다른 교체 기록에서 이미 IN 됩니다.`)
      return
    }
    // 시각을 고쳐 순서가 앞뒤로 옮겨질 수 있으므로, 앞 교체까지 모두 되돌려 처음 배치로 만든 뒤
    // 새 목록을 처음부터 다시 적용한다.
    revertSubsFrom(game.value.subs.slice(0, index), 0)
    const next = insertSubSorted(rest, record)
    applySubsFrom(next, 0)
    game.value.subs = next
    editingSubIndex.value = null
  } else {
    // 자리를 맞바꾼다 — 들어온 선수가 나간 선수의 슬롯(포지션)을 그대로 이어받는다.
    game.value.assigned = { ...game.value.assigned, [outSlot]: inPlayer, [inSlot]: outPlayer }
    game.value.subs = insertSubSorted(game.value.subs, record)
  }
  subOutSlot.value = null
  subInSlot.value = null
  syncSubTimeToClock() // 다음 교체는 다시 현재 시계부터
  // 교체만 durable lineup snapshot을 바꾼다. 기록/시계 자동 저장은
  // 이 경로를 타지 않으므로 대기방 구성이 흔들리지 않는다.
  persistSubstitutionSetup()
}

/** 잘못 넣은 교체 되돌리기 — 자리도 원래대로 돌려놓는다 */
function undoSub(index: number) {
  if (!game.value.subs[index]) return
  revertSubsFrom(game.value.subs, index)
  game.value.subs = game.value.subs.filter((_, i) => i !== index)
  applySubsFrom(game.value.subs, index)
  persistSubstitutionSetup()
}

/** 수정 중인 교체를 지운다 — editSub 에서 이미 그 교체 직전 배치로 되돌려 뒀으므로, 빼고 뒤 교체만 다시 적용한다. */
function deleteEditingSub() {
  const index = editingSubIndex.value
  if (index === null) return
  game.value.subs = game.value.subs.filter((_, i) => i !== index)
  applySubsFrom(game.value.subs, index)
  editingSubIndex.value = null
  subOutSlot.value = null
  subInSlot.value = null
  syncSubTimeToClock()
  persistSubstitutionSetup()
}

/**
 * 이미 저장된 교체 한 건을 고친다 — OUT 도 IN 도 잘못 골랐을 수 있으므로(예: 손흥민이
 * 아니라 황희찬이 나간 것이었다, 혹은 이강인이 아니라 다른 후보가 들어왔어야 했다),
 * 배치를 되돌려서 둘 다 다시 고를 수 있게 열되 — 지금 값 그대로 이미 선택해 둔다.
 * 그래서 아무것도 안 바꾸고 시각만 고쳐 Submit 해도 되고, 한쪽만 새로 골라도 된다.
 * 목록에서는 지우지 않고 그대로 남겨 둬서, 수정 중에도 기록이 계속 보인다.
 */
function editSub(index: number) {
  const s = game.value.subs[index]
  if (!s) return
  // 되돌린다: 뒤 교체들까지 역순으로 풀어 이 교체 직전 배치로 — outPlayer는 다시 필드로, inPlayer는 다시 벤치로
  revertSubsFrom(game.value.subs, index)
  const entries = Object.entries(game.value.assigned)
  const outSlot = entries.find(([, idx]) => idx === s.outPlayer)?.[0] // 되돌린 뒤 outPlayer 의 필드 슬롯
  const inSlot = entries.find(([, idx]) => idx === s.inPlayer)?.[0] // 되돌린 뒤 inPlayer 의 벤치 슬롯
  if (!outSlot || !inSlot) { applySubsFrom(game.value.subs, index); return }
  if (cardOpen.value) { cardOpen.value = false; resetCardDraft() }
  subOpen.value = true
  editingSubIndex.value = index
  subOutSlot.value = outSlot
  subInSlot.value = inSlot
  subMinute.value = Math.floor(s.seconds / 60)
  subSecond.value = s.seconds % 60
}

const subHalfLabel: Record<string, string> = { H1: '전반', H2: '후반', H3: '연장전반', H4: '연장후반' }
function findPlayer(playerId: string | null) {
  return squad.value.find(player => player.playerId === playerId)
}
function playerLabel(playerId: string | null) {
  const p = findPlayer(playerId)
  return p ? `${p.no} ${p.name}` : '-'
}

// 버튼은 항상 활성 상태로 둔다. 블락/실책이 언제 나올지 알 수 없기 때문에
// 상황에 따라 흐려지면 안 된다. 유효하지 않은 클릭은 각 핸들러에서 무시한다.
const flashCell = ref<{ col: number; row: number } | null>(null)
const flashKey = ref(0)
let flashTimer: ReturnType<typeof setTimeout> | undefined

const kickActs = [
  { k: 'C', label: 'Cross' },
  { k: 'P', label: 'Pass' },
]
const kickActs2 = [
  { k: 'K', label: 'Corner Kick' },
  { k: 'F', label: 'Free Kick' },
]
const kickResultActs = [
  { k: 'X', label: 'Failure' },
  { k: 'B', label: 'Blocking' },
]

// 시간순으로 진짜 마지막 레코드. displayRecord 가 "아직 결과를 기다리는 중"인지
// 판단하는 데 쓰인다 (아래 참고).
const lastRecord = computed(() => records.value[records.value.length - 1] ?? null)
const shootActs = [
  { k: 'S', label: 'Shooting' },
  { k: 'H', label: 'Heading' },
  { k: 'R', label: 'Free kick' },
]
const ACT_LABELS: Record<string, string> = Object.fromEntries(
  [...kickActs, ...kickActs2, ...shootActs].map(a => [a.k, a.label])
)

// 03.areacode.sql 스펙: 원본 캔버스 971x634, 가로 6칸 x 세로 3칸 = 18구역.
// gi_part(진영선택 L/R) + 현재 half(전/후반)로 dir(L/R)이 정해지고, dir에 따라 번호가 반전된다.
const COL_BOUNDS = [0, 152, 318, 484, 651, 818, 971] // 6칸 경계 (971 기준)
const ROW_BOUNDS = [0, 180, 451, 634] // 3칸 경계 (634 기준, 위→아래)
const COL_PCT = COL_BOUNDS.map(v => (v / 971) * 100)
const ROW_PCT = ROW_BOUNDS.map(v => (v / 634) * 100)

const pendingCell = ref<{ col: number; row: number } | null>(null)
const cellRect = computed(() => {
  if (!flashCell.value) return null
  const { col, row } = flashCell.value
  return {
    left: COL_PCT[col] + '%',
    width: (COL_PCT[col + 1] - COL_PCT[col]) + '%',
    top: ROW_PCT[row] + '%',
    height: (ROW_PCT[row + 1] - ROW_PCT[row]) + '%',
  }
})

// 짧게 클릭(보기)했거나 길게 눌러 수정 중인 레코드의 위치를 경기장에 계속 표시한다
// (깜빡였다 사라지지 않고 유지됨). posX/posY(클릭한 정확한 좌표)가 있으면 점으로,
// 없으면(좌표 없이 만들어진 옛 레코드) area 가 속한 구역 사각형으로 대신 보여준다.
const peekRecord = computed(() => records.value.find(r => r.id === peekId.value) ?? null)
const editingRecord = computed(() => records.value.find(r => r.id === editingId.value) ?? null)
const editClockHalf = computed(() => editingRecord.value?.half ?? halfCode.value)
const infoRecord = computed(() => editingRecord.value ?? peekRecord.value)

// 길게 눌러 수정 중인 레코드가 있으면, 위쪽 시계는 진행 시각 대신 그 레코드의 시간을
// 보여준다. 수정 화면에서 짧게 눌러 기준 시각을 잡았으면 그 시각을 보여준다(clockSeconds).
// seconds.value(전/후반 종료 시각, 나가기 시 저장되는 값)는 그대로 유지되므로 화면 표시만 바뀐다.
const displayClock = computed(() => formatMatchClock(
  editingRecord.value ? editSeconds.value : clockSeconds.value,
  editingRecord.value ? editClockHalf.value : halfCode.value,
))

// Kick/Shooting 패널에 "채워서" 보여줄 레코드. 레코드를 클릭/롱프레스해서 보고 있는
// 중이면 그 레코드를 그대로 보여준다. 아무것도 안 보고 있을 때는 마지막 레코드가
// 아직 결과를 기다리는 중(res==='O')인 경우에만 보여준다 — 결과(X/B 등)까지 이미
// 확정된 레코드는 끝난 것이므로, 다음 입력을 새로 받을 수 있게 아무것도 표시하지 않는다.
const displayRecord = computed(() => {
  if (infoRecord.value) return infoRecord.value
  return lastRecord.value?.res === 'O' ? lastRecord.value : null
})

// 위 레코드의 act 를 채워서 보여준다. act 가 없는 레코드(결과 전용)면 아무 액트도
// 채우지 않는다 — 예를 들어 P 가 B 로 막힌 직후엔 P 를 더 이상 채우지 않는다.
// 수정 중일 때는 저장된 값이 아니라 아직 적용 전인 임시값(editAct)을 보여준다.
// 기록표에서 짧게 눌러 보는(peek) 중이면 그 레코드에 입력했던 액트를 켜서 보여준다.
const activeAct = computed(() => (
  editingId.value ? editAct.value
    : pendingShot.value ? pendingShot.value.act
      : peekRecord.value ? peekRecord.value.act
        : null
) || null)

// 터치펜으로 방금 입력한 액트/결과 버튼을 hover 처럼 계속 표시해, 무엇을 눌렀는지 다음
// 입력 전까지 확인할 수 있게 한다. 그 기록이 삭제되면 표시도 사라지고, 수정/peek 중에는
// on 표시와 헷갈리지 않게 숨긴다. 다음 입력을 위해 위치를 새로 찍으면 바로 지운다.
const lastTap = ref<{ id: string; key: string } | null>(null)
const recentTapKey = computed(() => {
  const tap = lastTap.value
  if (!tap || pendingPos.value || editingId.value || peekRecord.value) return null
  return records.value.some(r => r.id === tap.id) ? tap.key : null
})

// 입력 방식은 이 기기의 환경설정이며 경기·다른 분석관의 설정과 공유하지 않는다.
const pressing = ref<{ key: string; pointerId: number; inside: boolean; mode: 'press' | 'release'; commit: () => void } | null>(null)
const inputTriggerMode = ref<'press' | 'release'>(readInputTriggerMode())
const pressingKey = computed(() => (pressing.value?.inside ? pressing.value.key : null))

function readInputTriggerMode(): 'press' | 'release' {
  try { if (typeof localStorage !== 'undefined' && localStorage.getItem('did-input-trigger-mode') === 'release') return 'release' } catch { /* default below */ }
  return 'press'
}

function setInputTriggerMode(mode: 'press' | 'release') {
  pressing.value = null
  inputTriggerMode.value = mode
  try { if (typeof localStorage !== 'undefined') localStorage.setItem('did-input-trigger-mode', mode) } catch { /* keep session preference */ }
}

function isInsideEl(e: PointerEvent) {
  const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
  return e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom
}

function inputFeedback(target: EventTarget | null) {
  // Feedback must never delay or prevent the input when unsupported/blocked.
  try { if (typeof navigator !== 'undefined') navigator.vibrate?.(12) } catch { /* optional device feedback */ }
  try {
    const button = target as HTMLElement | null
    button?.animate?.([
      { transform: 'translateY(0) scale(1)' },
      { transform: 'translateY(3px) scale(.95)', offset: .3 },
      { transform: 'translateY(0) scale(1)' },
    ], { duration: 140, easing: 'ease-out' })
  } catch { /* CSS pressed state remains available */ }
}

function pressStart(key: string, e: PointerEvent, commit: () => void) {
  if (e.isPrimary === false || e.button !== 0 || pressing.value) return
  e.preventDefault()
  pressing.value = { key, pointerId: e.pointerId, inside: true, mode: inputTriggerMode.value, commit }
  try { (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId) } catch { /* noop */ }
  inputFeedback(e.currentTarget)
  if (inputTriggerMode.value === 'press') commit()
}

function pressMove(e: PointerEvent) {
  const p = pressing.value
  if (!p || p.pointerId !== e.pointerId) return
  const inside = isInsideEl(e)
  if (p.inside !== inside) p.inside = inside
}

function pressEnd(key: string, e: PointerEvent) {
  const p = pressing.value
  if (!p || p.key !== key || p.pointerId !== e.pointerId) return
  pressing.value = null
  if (p.mode === 'release' && isInsideEl(e)) p.commit()
}

function pressKeyboard(e: MouseEvent, commit: () => void) {
  // Keyboard/assistive activation has no pointerdown; pointer-generated clicks
  // must not duplicate the input already committed on pointerdown.
  if (e.detail === 0 && !pressing.value) {
    inputFeedback(e.currentTarget)
    commit()
  }
}

function pressCancel(e: PointerEvent) {
  if (pressing.value?.pointerId === e.pointerId) pressing.value = null
}

function commitShootAct(actKey: string) {
  sizeGoalDismissed.value = false
  clickAct(actKey, true)
}

// 위 레코드의 결과가 X/B 면 그 결과 버튼도 "선택됨"으로 보여준다.
// 하나의 레코드에 act 와 res(X/B) 가 함께 있는 경우(예: 표에서 "P|B" 한 줄로 보이는
// 레코드를 직접 클릭해서 보는 중) 는 activeAct 와 동시에 채워진다 — 의도된 동작이다.
// 수정 중일 때는 저장된 값이 아니라 아직 적용 전인 임시값(editRes)을 보여준다.
const activeResult = computed(() => {
  if (editingId.value) return editRes.value
  const res = peekRecord.value?.res
  return res === 'X' || res === 'B' ? res : null
})

// 수정 중일 때는 저장된 좌표가 아니라 아직 적용 전인 임시 위치(editPos)를 보여준다.
const displayPos = computed(() => {
  if (editingId.value) return editPos.value
  const r = infoRecord.value
  return r && r.posX !== undefined && r.posY !== undefined ? { x: r.posX, y: r.posY } : null
})
const infoMarkerPos = computed(() => (
  displayPos.value ? { left: displayPos.value.x + '%', top: displayPos.value.y + '%' } : null
))
const lastInputMarkerPos = computed(() => {
  const last = lastInputPos.value
  if (!last || pendingPos.value || infoMarkerPos.value) return null
  const rec = records.value.find(r => r.id === last.id)
  if (!rec) return null
  // 그 기록을 수정해 위치가 바뀌었으면 입력 당시 좌표가 아니라 지금 저장된 좌표를 보여준다.
  const x = rec.posX ?? last.x
  const y = rec.posY ?? last.y
  return { left: x + '%', top: y + '%' }
})
// 방금 입력한 기록 행 — 경기장의 마지막 입력 점과 같은 기록을 청록색으로 표시한다.
// 새 위치를 찍어 가안 행이 생기거나 다른 기록을 보거나 수정하는 중에는 그쪽 표시를 따른다.
const justEnteredId = computed(() => {
  if (!lastInputPos.value || pendingPos.value || peekId.value || editingId.value) return null
  return lastInputPos.value.id
})
const infoCellRect = computed(() => {
  if (displayPos.value) return null // 정확한 좌표가 있으면 사각형 대신 점으로 보여준다
  const r = editingId.value ? editingRecord.value : infoRecord.value
  if (!r) return null
  const { col, row } = cellFromArea(r.area)
  return {
    left: COL_PCT[col] + '%',
    width: (COL_PCT[col + 1] - COL_PCT[col]) + '%',
    top: ROW_PCT[row] + '%',
    height: (ROW_PCT[row + 1] - ROW_PCT[row]) + '%',
  }
})

// 골 기록(GOAL/GB/GX/H/HX/L/LX/R/RX)을 보고 있는 중이면, 그때 찍은 골대 안 좌표(shootPosX/Y,
// footballX 628x300 원본 좌표)를 .goal 래퍼 전체 대비 비율로 바꿔 점으로 보여준다.
// .goal 은 이 좌표계(628x300)를 기준으로 goalZone/hxDivider/meterGuide 가 이미 배치돼 있어
// 그대로 나눠 쓰면 프레임 안/밖 어느 위치든 정확히 맞는다.
const GOAL_ZONE_RESULTS = new Set<string>(['GOAL', 'GB', 'GX', 'H', 'HX', 'L', 'LX', 'R', 'RX'])
// 수정(long-press) 중인 슛 레코드만 골대를 다시 찍을 수 있다 — 그냥 보기(peek, 짧게 클릭)만
// 하는 중엔 editShootZone 이 비어 있으므로 .goal 이 활성화되지 않는다.
// 골대 결과가 이미 있는 슛은 물론, 결과 없이 'O' 로 남은 슛(S/H/R)을 수정할 때도 골대를 켠다.
const isEditingShoot = computed(() => editingId.value !== null && (
  editShootZone.value !== null || editAct.value === 'S' || editAct.value === 'H' || editAct.value === 'R'
))
// Opening a different shot or selecting a shot act reopens the goal overlay.
watch([() => pendingShot.value?.id, editingId, isEditingShoot], () => {
  sizeGoalDismissed.value = false
})
const sizeGoalActive = computed(() => pendingShot.value !== null || isEditingShoot.value)

const infoGoalPos = computed(() => {
  if (editingId.value) {
    if (!editShootZone.value || !editShootPos.value) return null
    if (editShootZone.value === 'LX' || editShootZone.value === 'HX' || editShootZone.value === 'RX') return null
    const frac = goalPointToScreenFraction(editShootZone.value, editShootPos.value)
    return { left: frac.left * 100 + '%', top: frac.top * 100 + '%' }
  }
  const r = infoRecord.value
  if (!r || r.shootPosX === undefined || r.shootPosY === undefined) return null
  if (!GOAL_ZONE_RESULTS.has(r.res)) return null
  if (r.res === 'LX' || r.res === 'HX' || r.res === 'RX') return null
  const frac = goalPointToScreenFraction(r.res as GoalZoneResult, { x: r.shootPosX, y: r.shootPosY })
  return { left: frac.left * 100 + '%', top: frac.top * 100 + '%' }
})

function cellFromPos(pos: { x: number; y: number }) {
  const px = (pos.x / 100) * 971
  const py = (pos.y / 100) * 634
  let col = COL_BOUNDS.length - 2
  for (let i = 0; i < COL_BOUNDS.length - 1; i++) {
    if (px < COL_BOUNDS[i + 1]) { col = i; break }
  }
  let row = ROW_BOUNDS.length - 2
  for (let i = 0; i < ROW_BOUNDS.length - 1; i++) {
    if (py < ROW_BOUNDS[i + 1]) { row = i; break }
  }
  return { col, row }
}

// 카드 입력·선수교체·선수선택 중에 경기장·기록표를 터치하면 Cancel/Close 를 누른 것과 같이
// 그 창을 닫는다 — 창을 따로 안 닫고 바로 기록을 이어서 찍을 수 있게 해준다.
// 경기장은 창을 닫은 그 터치로 위치 입력까지 이어서 처리한다(clickPitch).
function closeOverlayPanelsOnOutsideTouch(e: Event): boolean {
  if (cardOpen.value) { e.stopPropagation(); cancelCards(); return true }
  if (subOpen.value) { e.stopPropagation(); closeSubPanel(); return true }
  // 선수선택 창은 Cancel 과 같이 닫되 터치는 막지 않는다 — 기록표 행 보기/Select 도 그 터치로 이어진다.
  // (Submit OFF 로 이미 고른 선수가 표시 대기 중이면 그 선수는 저장하고 닫는다.)
  if (playerPickFor.value) {
    if (pickSubmitTimer) {
      clearTimeout(pickSubmitTimer)
      pickSubmitTimer = null
      submitPlayer()
    } else {
      cancelPlayerPick()
    }
  }
  return false
}

function clickPitch(e: MouseEvent) {
  closeOverlayPanelsOnOutsideTouch(e)
  // 구간 수정 중에 경기장을 찍으면 새 입력으로 보고 구간 수정 모드를 닫는다(델타는 적용하지 않음).
  closeRangeMode()

  const el = e.currentTarget as HTMLElement
  const rect = el.getBoundingClientRect()
  const x = ((e.clientX - rect.left) / rect.width) * 100
  const y = ((e.clientY - rect.top) / rect.height) * 100

  // 수정 중이면 새 레코드를 만들지 않고, 지금 수정 중인 레코드의 위치만 바꾼다.
  if (editingId.value) {
    editPos.value = { x, y }
    return
  }

  // 경기장을 새로 찍으면 보고 있던(peek) 레코드의 위치/액트 하이라이트는 지운다 —
  // 이제부터는 새 입력을 하는 것이므로 옛 레코드 표시가 계속 남아있으면 안 된다.
  peekId.value = null
  // A new position starts live input immediately, before ACT/result selection.
  // Completed-record correction keeps its explicitly chosen historical time.
  if (!isEditMode) {
    historyPinned.value = false
    anchorSeconds.value = null
  }
  // 결과를 고르지 않은 채 새 위치를 찍으면 대기 중이던 슛 초안은 버려진다(레코드로 남지 않았으므로).
  pendingShot.value = null
  pendingFramePos.value = null
  pendingOuterScreenPos.value = null
  pendingOuterResult.value = null

  const nextCell = cellFromPos({ x, y })
  pendingPos.value = { x, y }
  pendingSeconds.value = clockSeconds.value
  pendingCell.value = nextCell
  void scrollRowIntoView('__draft__')
  // 연속으로 빠르게 위치를 찍어도 하이라이트 DOM을 새로 만들어
  // zoneFlash 애니메이션이 매번 첫 프레임부터 다시 시작되게 한다.
  flashKey.value += 1
  flashCell.value = nextCell
  if (flashTimer) clearTimeout(flashTimer)
  flashTimer = setTimeout(() => { flashCell.value = null }, 420)
}

/** area 코드(1~18) → 경기장 셀(col/row). areaFromPos 의 역변환. 기록 수정 화면에서 위치를 보여줄 때 쓴다. */
function cellFromArea(area: number) {
  const isFirstHalf = half.value === '전반'
  const dir = (gi_part.value === 'L') === isFirstHalf ? 'L' : 'R'
  const zoneR = dir === 'L' ? 19 - area : area
  const col = Math.floor((zoneR - 1) / 3)
  const rowOffsetR = zoneR - col * 3 // 1=bottom, 2=mid, 3=top
  const row = rowOffsetR === 1 ? 2 : rowOffsetR === 2 ? 1 : 0
  return { col, row }
}

function areaFromPos(pos: { x: number; y: number }) {
  const { col, row } = cellFromPos(pos)
  // row: 0=top, 1=mid, 2=bottom. R 기준 번호 = col*3 + (row가 bottom=1,mid=2,top=3 순서)
  const rowOffsetR = row === 2 ? 1 : row === 1 ? 2 : 3
  const zoneR = col * 3 + rowOffsetR

  // 전반(H1/H3 개념)이면 gi_part 그대로, 후반(H2/H4)이면 반대쪽으로 스위치
  const isFirstHalf = half.value === '전반'
  const dir = (gi_part.value === 'L') === isFirstHalf ? 'L' : 'R'
  const zone = dir === 'L' ? 19 - zoneR : zoneR
  return String(zone)
}

// 액트 버튼(C/P/K/F/S/H/R): 새 레코드를 만든다. res 는 'O'(진행중)로 시작 — 슛(S/H/R)도
// 예외 없이 마찬가지다. 다만 슛은 골 존 결과가 나오기 전까지 res:'O' 로 표에 남아있고,
// 그 id 를 pendingShot 에 들고 있다가 결과가 정해지면 같은 레코드를 덮어쓴다.
function clickAct(actKey: string, isShot: boolean) {
  // 수정 중이면 새 레코드를 만들지 않고, 지금 수정 중인 레코드의 액트만 바꾼다.
  if (editingId.value) {
    // 선택된 액트를 한 번 더 누르면 해제한다. 결과(X/B)가 남는 경우에만 풀어 준다 —
    // 액트도 결과도 없는 빈 기록은 만들지 않는다.
    if (editAct.value === actKey) {
      if (editActConvertible.value) {
        // X/B 단독 기록에 액트를 골랐다가 다시 누르면 원래 X/B 로 되돌린다.
        const orig = records.value.find(r => r.id === editingId.value)?.res
        editAct.value = ''
        editRes.value = orig === 'X' || orig === 'B' ? orig : null
      } else if (editResClearable.value && editRes.value) {
        // C|B 같은 기록은 액트만 풀어 B 단독 기록으로 바꾼다(적용 시 반영).
        editAct.value = ''
      }
      return
    }
    editAct.value = actKey as Exclude<ActCode, ''>
    // 슛 기록이면 액트가 바뀌는 순간 골대 좌표를 지운다 — 슛끼리(S→H) 바꿔도 다시 찍게 한다.
    if (editShootZone.value || editShootCleared.value) {
      editShootZone.value = null
      editShootPos.value = null
      editShootDspRange.value = undefined
      editShootCleared.value = true
      pendingFramePos.value = null
      pendingOuterResult.value = null
      pendingOuterScreenPos.value = null
    }
    // X/B 로 바꾸려던 중에 액트를 다시 고르면 X/B 변환은 취소한다.
    if (editResConvertible.value || editActConvertible.value) editRes.value = null
    return
  }
  if (!pendingPos.value) return
  // PK 점 근처를 찍고 R 을 누르면 PK — 위치를 정확히 11m 인 PK 점에 맞추고 isPk 를 저장한다.
  const pkSpot = actKey === 'R' ? pkSpotNear(pendingPos.value) : null
  const pos = pkSpot ?? pendingPos.value
  const rec = createActRecord(
    actKey as Exclude<ActCode, ''>,
    draftSeconds.value,
    Number(areaFromPos(pos)),
    { posX: pos.x, posY: pos.y, half: halfCode.value, ...(pkSpot ? { isPk: true } : {}) }
  )
  records.value.push(rec)
  markRecordDirty(rec.id)
  lastTap.value = { id: rec.id, key: actKey }
  if (isEditMode || historyPinned.value) placeInsertedRecords([rec.id])
  if (isShot) {
    pendingShot.value = {
      id: rec.id,
      act: rec.act as Exclude<ActCode, ''>,
      seconds: rec.seconds,
      area: rec.area,
      posX: rec.posX,
      posY: rec.posY,
    }
  }
  lastInputPos.value = { id: rec.id, ...pendingPos.value }
  pendingPos.value = null
  pendingCell.value = null
  flashCell.value = null
}

// X/B: C/P 와 마찬가지로 위치를 먼저 찍어야 누를 수 있다 (실책·블락이 일어난 지점).
// 직전 액트 레코드에 결과를 기록하고, 그 위치를 area 로 하는 결과 레코드를 하나 더 남긴다.
function clickResult(res: 'X' | 'B') {
  // 수정 중이면 새 레코드를 만들지 않고, 지금 수정 중인 레코드의 결과만 바꾼다.
  // 원래 결과가 X/B 였던 레코드는 X↔B 로 바꾸고, 액트 레코드는 X/B 단독 레코드로
  // 바꾼다(같은 버튼을 다시 누르면 원래 액트로 되돌림). 적용을 눌러야 반영된다.
  if (editingId.value) {
    if (editResConvertible.value) {
      if (editRes.value === res) {
        editRes.value = null
        editAct.value = editOrigAct.value
      } else {
        editRes.value = res
        editAct.value = ''
        // 더 이상 슛이 아니므로 골대 UI 로 결과를 즉시 덮어쓰지 못하게 막는다.
        editShootZone.value = null
      }
    } else if (editActConvertible.value) {
      editRes.value = res
      editAct.value = ''
    } else if (editResClearable.value) {
      // 액트를 해제한 상태면 결과까지 풀 수 없다(빈 기록 방지) — X↔B 전환만 한다.
      editRes.value = editRes.value === res && editAct.value ? null : res
    } else if (editRes.value !== null) editRes.value = res
    return
  }
  if (!pendingPos.value) return
  // 수정 화면에서는 기록 사이에 끼워 넣으므로 맨 끝이 아니라, 새 결과가 놓일 시각 바로 앞의
  // 기록이 마감 대상이다(같은 초면 기존 기록 뒤에 놓이므로 <=).
  const last = isEditMode || historyPinned.value
    ? [...visibleRecords.value].reverse().find(r => r.seconds <= draftSeconds.value)
    : records.value[records.value.length - 1]
  // 마지막 입력 점은 방금 찍은 위치의 기록에 붙인다 — 액트를 마감한 경우 액트가 아니라 새 결과 기록.
  let markerId: string | undefined
  if (last && last.res === 'O') {
    const beforeIds = new Set(records.value.map(record => record.id))
    applyResult(records.value, last.id, res, {
      seconds: draftSeconds.value,
      area: Number(areaFromPos(pendingPos.value)),
      pos: { x: pendingPos.value.x, y: pendingPos.value.y },
    })
    markRecordDirty(last.id)
    lastTap.value = { id: last.id, key: res }
    for (const record of records.value) if (!beforeIds.has(record.id)) markRecordDirty(record.id)
    const resultRec = records.value.find(record => !beforeIds.has(record.id))
    markerId = resultRec?.id
    if (resultRec && (isEditMode || historyPinned.value)) placeInsertedRecords([resultRec.id])
    // 골 존 결과를 기다리던 슛이 여기(킥 패널 X/B)로 먼저 마감되면(골문 도달 전 저지),
    // 그 레코드는 이미 끝난 것이므로 골 존을 또 눌러 덮어쓰지 못하게 참조를 지운다.
    if (pendingShot.value?.id === last.id) pendingShot.value = null
  } else {
    // 진행중(res:'O')인 액트가 없을 때는 액트 없이 X/B 만 단독으로 입력한다
    // (예: 특정 액트 없이 벌어진 실책/블락). 나중에 이 레코드의 시간을 고쳐 어떤
    // 액트 바로 뒤로 옮기면 그 액트도 자동으로 마감된다 — closePrecedingOpenAct 참고.
    const rec = createResultRecord(res, draftSeconds.value, Number(areaFromPos(pendingPos.value)), {
      posX: pendingPos.value.x, posY: pendingPos.value.y, half: halfCode.value,
    })
    records.value.push(rec)
    markRecordDirty(rec.id)
    lastTap.value = { id: rec.id, key: res }
    if (isEditMode || historyPinned.value) placeInsertedRecords([rec.id])
    closePrecedingOpenAct(records.value, rec.id)
    const recIndex = records.value.findIndex(record => record.id === rec.id)
    const previous = recIndex > 0 ? records.value[recIndex - 1] : null
    if (previous) markRecordDirty(previous.id)
  }
  lastInputPos.value = { id: markerId ?? lastTap.value!.id, ...pendingPos.value }
  pendingPos.value = null
  pendingCell.value = null
  flashCell.value = null
}

// 골대 존: 새 레코드를 만들지 않고, clickAct 에서 이미 만들어둔 슛 레코드(res:'O')의
// res 만 덮어쓴다 — C/P/K/F 를 X/B 로 마감할 때와 같은 방식(applyResult 재사용).
// 수정 중(editingId)이면, 시간/액트/위치 같은 다른 필드와 달리 "적용"을 기다리지 않고
// 버튼을 누르는 즉시 레코드에 반영한다 — 위치를 찍고 B/GOAL/X로 결과를 고르는 그 자체가
// 이미 확정 동작이라, 한 번 더 적용을 눌러야 하면 오히려 방금 한 조정이 아직 안 끝난
// 것처럼 헷갈린다.
function recordGoalResult(zone: Exclude<ResCode, 'O' | ''>, point?: { x: number; y: number }) {
  // Immediate result buttons supersede an unconfirmed L/H/R position.
  pendingOuterResult.value = null
  if (editingId.value) {
    editShootZone.value = zone as GoalZoneResult
    editShootPos.value = point ?? null
    editShootDspRange.value = point ? isWithinGoalOneMeter(point) : undefined
    const rec = records.value.find(r => r.id === editingId.value)
    if (rec) {
      rec.res = zone
      markEdited(rec)
      if (point) {
        rec.shootPosX = point.x
        rec.shootPosY = point.y
        rec.shootDspRange = isWithinGoalOneMeter(point)
      } else if (zone === 'LX' || zone === 'HX' || zone === 'RX') {
        // 좌표 없이 기록하는 바깥 존은 예전 좌표가 남지 않게 지운다.
        rec.shootPosX = undefined
        rec.shootPosY = undefined
        rec.shootDspRange = undefined
      }
    }
    // LX/HX/RX 는 위치 없이 누르는 것 자체가 최종 결정이라, "적용"까지 바로 눌러
    // 함께 고친 시간·위치 등도 반영하고 수정 모드를 닫는다.
    if (zone === 'LX' || zone === 'HX' || zone === 'RX') applyEdit()
    return
  }
  if (!pendingShot.value) return
  applyResult(records.value, pendingShot.value.id, zone, {
    shootPos: point,
    shootDspRange: point ? isWithinGoalOneMeter(point) : undefined,
  })
  markRecordDirty(pendingShot.value.id)
  pendingShot.value = null
}

// 골대 UI(.goal 래퍼) 안에서 골문 프레임(.goalFrame)이 차지하는 비율.
// CSS 의 .goalFrame{left:15%;right:15%;top:42%;bottom:0} 과 반드시 같이 맞춰야 한다.
const FRAME_TOP = 0.42
const FRAME_SIDE = 0.15
// "포스트·크로스바 바깥 1m" 경계선 = 프레임 자체 크기(7.32m×2.44m) 기준으로 1m가
// 래퍼 대비 몇 %인지 계산해서 프레임 경계에서 빼준다. 손으로 어림잡은 값이 아니라
// GOAL_TARGET(실측 규격)에서 그대로 유도한 값이다 — CSS 의 .meterGuide/.hxDivider 도 같이 맞춰야 한다.
const FRAME_WIDTH_FRAC = 1 - FRAME_SIDE * 2 // 0.70
const FRAME_HEIGHT_FRAC = 1 - FRAME_TOP // 0.58
const GUIDE_SIDE = FRAME_SIDE - (FRAME_WIDTH_FRAC / GOAL_TARGET.meters.width) // ≈ 0.0544
const GUIDE_TOP = FRAME_TOP - (FRAME_HEIGHT_FRAC / GOAL_TARGET.meters.height) // ≈ 0.1823

// 골문 프레임 안쪽 클릭: 바로 기록하지 않고 위치 마커만 세부 조정한다.
// 확정은 아래 B/GOAL/X 버튼을 눌러야 이루어진다.
const pendingFramePos = ref<{ x: number; y: number } | null>(null)
// H/L/R positions stay local until Apply, for both new and edited shots.
const pendingOuterResult = ref<{ id: string; zone: 'H' | 'L' | 'R'; point: { x: number; y: number } } | null>(null)
const pendingOuterScreenPos = ref<{ left: string; top: string } | null>(null)
function clickGoalFrame(e: MouseEvent) {
  const rect = (e.currentTarget as HTMLElement).getBoundingClientRect()
  pendingOuterScreenPos.value = null
  pendingOuterResult.value = null
  pendingFramePos.value = {
    x: (e.clientX - rect.left) / rect.width,
    y: (e.clientY - rect.top) / rect.height,
  }
}
// 확정 전 임시 마커(.frameMarker)를 .goalFrame 안에서 CSS 퍼센트로 두면, .goalFrame 의
// border(10px)만큼 자식 위치 기준 박스가 줄어들어(퍼센트는 padding box 기준) 클릭 지점과
// 실제 표시 위치가 살짝 어긋난다 — getBoundingClientRect() 로 잰 클릭 비율은 border 를
// 포함한 박스 기준이라 서로 다른 기준을 쓰게 되는 셈이다. 그래서 버튼을 눌러 확정하는
// 순간(같은 비율을 goalPointToScreenFraction 로 .goal 전체 기준 변환) 위치가 다시 튀어
// 보였다. 애초에 같은 .goal 기준 변환식을 써서 임시 마커도 .goal 의 자식으로 두면
// 클릭 시점과 확정 시점의 위치가 완전히 같아진다.
const pendingFrameScreenPos = computed(() => {
  if (!pendingFramePos.value) return null
  return {
    left: (FRAME_SIDE + pendingFramePos.value.x * FRAME_WIDTH_FRAC) * 100 + '%',
    top: (FRAME_TOP + pendingFramePos.value.y * FRAME_HEIGHT_FRAC) * 100 + '%',
  }
})
// B/GOAL/X: 프레임 안쪽에서 마커로 찍어둔 위치를 결과로 확정한다. 새로 찍은 위치가 없으면,
// 수정 중인 슛의 기존 프레임 위치를 그대로 써서 결과만 바꾼다(아래 분기).
// 버튼 표시는 B/GOAL/X 그대로지만, 골키퍼 액션이므로 저장값은 GB/GX로 킥 패널의 B/X와 구분한다.
function confirmGoalFrame(result: 'B' | 'GOAL' | 'X') {
  const zone = result === 'B' ? 'GB' : result === 'X' ? 'GX' : 'GOAL'
  if (pendingFramePos.value) {
    recordGoalResult(zone, goalFramePoint(pendingFramePos.value.x, pendingFramePos.value.y))
    pendingFramePos.value = null
    // 수정 중이면 B/GOAL/X 를 누르는 것으로 수정을 끝낸다 — 적용 버튼을 따로 누르지 않아도 된다.
    if (editingId.value) applyEdit()
    return
  }
  // 수정 중이고 결과가 이미 B/GOAL/X(GB/GOAL/GX)인 슛이면, 새로 찍지 않아도 그 자리 그대로
  // 결과만 바꾸고 바로 적용한다 — 위치는 안 건드리고 B/GB/X 분류만 고치고 싶을 때 새로
  // 다시 찍거나 적용을 누를 필요가 없게 한다.
  if (editingId.value &&
    (editShootZone.value === 'GOAL' || editShootZone.value === 'GB' || editShootZone.value === 'GX')) {
    recordGoalResult(zone, editShootPos.value ?? undefined)
    applyEdit()
  }
}

// Position adjustments are a local preview, never a durable record mutation.
function clickOuterZone(e: MouseEvent, zone: 'H' | 'L' | 'R') {
  const id = editingId.value ?? pendingShot.value?.id
  if (!id) return
  const rect = (e.currentTarget as HTMLElement).closest('.goal')!.getBoundingClientRect()
  const x = (e.clientX - rect.left) / rect.width
  const y = (e.clientY - rect.top) / rect.height

  // Choosing an outer position replaces an unconfirmed frame position.
  pendingFramePos.value = null

  // L/H/R은 영역 이름만 고르는 버튼이 아니라 실제 위치 입력 영역이다.
  pendingOuterScreenPos.value = { left: `${x * 100}%`, top: `${y * 100}%` }

  const point = zone === 'H' ? goalOuterPoint('HX', x, y / FRAME_TOP)
    : zone === 'L' ? goalOuterPoint('LX', x / FRAME_SIDE, (y - FRAME_TOP) / (1 - FRAME_TOP))
    : goalOuterPoint('RX', (x - (1 - FRAME_SIDE)) / FRAME_SIDE, (y - FRAME_TOP) / (1 - FRAME_TOP))
  pendingOuterResult.value = { id, zone, point }
  if (editingId.value) {
    editShootZone.value = zone
    editShootPos.value = point
    editShootDspRange.value = isWithinGoalOneMeter(point)
  }
}

function confirmOuterPosition() {
  const outer = pendingOuterResult.value
  if (!outer || editingId.value || pendingShot.value?.id !== outer.id) return
  recordGoalResult(outer.zone, outer.point)
}

function cancelOuterPosition() {
  pendingOuterResult.value = null
  pendingOuterScreenPos.value = null
}

// LX/HX/RX는 좌표가 없는 결과 버튼이다. 골대 주변의 좁은 실측 영역에 버튼을 끼워 넣지 않고
// 같은 크기의 독립 버튼으로 선택한다.
function selectOuterMiss(zone: 'LX' | 'HX' | 'RX') {
  pendingFramePos.value = null
  pendingOuterScreenPos.value = null
  recordGoalResult(zone)
}

// DAP 레코드의 선수 입력
function openPlayerPick(recordId: string) {
  pinHistory(recordId)
  playerPickFor.value = recordId
  pickedPlayerId.value = records.value.find(r => r.id === recordId)?.playerId ?? null
}
// 교체 선수창 IN/OUT 보기도 Submit ON/OFF 처럼 창을 닫아도 유지하고 기기별로 기억한다.
const PICK_SWAP_VIEW_KEY = 'did:pickSwapView'
onMounted(() => {
  try { pickSwapView.value = localStorage.getItem(PICK_SWAP_VIEW_KEY) === '1' } catch { }
})
function togglePickSwapView() {
  pickSwapView.value = !pickSwapView.value
  try { localStorage.setItem(PICK_SWAP_VIEW_KEY, pickSwapView.value ? '1' : '0') } catch { }
}
function cancelPlayerPick() {
  playerPickFor.value = null
  pickedPlayerId.value = null
}
function submitPlayer() {
  if (!pickedPlayerId.value) return
  const rec = records.value.find(r => r.id === playerPickFor.value)
  if (rec) {
    rec.playerId = pickedPlayerId.value
    markRecordPlayerSet(rec.id)
    game.value.records = records.value
  }
  cancelPlayerPick()
}

// Submit ON(기본): 선수를 고른 뒤 Submit 을 눌러야 저장된다. OFF: 선수를 누르는 즉시 저장하고 창을 닫는다. 기기별로 기억한다.
const PICK_SUBMIT_ON_KEY = 'did:pickSubmitOn'
const pickSubmitOn = ref(true)
onMounted(() => {
  try { pickSubmitOn.value = localStorage.getItem(PICK_SUBMIT_ON_KEY) !== '0' } catch { }
})
function togglePickSubmit() {
  pickSubmitOn.value = !pickSubmitOn.value
  try { localStorage.setItem(PICK_SUBMIT_ON_KEY, pickSubmitOn.value ? '1' : '0') } catch { }
}
// OFF 일 때도 고른 선수가 선택 표시(노란 카드)로 잠깐 보인 뒤 저장·닫힘 — 그 사이 추가 터치는 무시한다.
let pickSubmitTimer: ReturnType<typeof setTimeout> | null = null
function pickPlayer(playerId: string) {
  if (pickSubmitTimer) return
  pickedPlayerId.value = playerId
  if (pickSubmitOn.value) return
  const recordId = playerPickFor.value
  pickSubmitTimer = setTimeout(() => {
    pickSubmitTimer = null
    if (playerPickFor.value === recordId) submitPlayer()
  }, 100)
}
// 잘못 넣은 선수를 기록에서 지우고 창을 닫는다.
function resetPlayerPick() {
  const rec = records.value.find(r => r.id === playerPickFor.value)
  if (rec?.playerId) {
    rec.playerId = undefined
    markRecordPlayerClear(rec.id)
    game.value.records = records.value
  }
  cancelPlayerPick()
}

// 전반/후반 종료: 스코어·기록을 공유 상태에 저장하고 대기 화면(TeamSelection)으로
// 돌아간다. "경기를 종료할지"는 이제 이 화면이 아니라 TeamSelection 이 판단한다
// (전반/후반 모두 끝나면 그 화면에서 수정/다음 단계를 고르게 되어 있다).
function saveToStore() {
  game.value.records = records.value
  game.value.homeScore = homeScore.value
  game.value.awayScore = awayScore.value
  game.value.seconds = seconds.value
  // 지금 보고 있는 half 의 확정 시간도 같이 남긴다 — "수정"에서 전반↔후반을 오갈 때
  // 서로의 시간을 정확히 복원하기 위함이다.
  if (half.value === '전반') game.value.h1Seconds = seconds.value
  else game.value.h2Seconds = seconds.value
}

const returnTo = useReturnNavigation()
// 앱 안의 버튼/종료 흐름으로 나가는 중인지. 아니면(태블릿 뒤로가기) 아래 가드가 이동을 막고
// "대기방으로 나가기"와 같은 확인 절차를 거치게 한다.
let leavingToLobby = false
function exitDeletedMatch() {
  if (disposed) return
  disposed = true
  leavingToLobby = true
  stopCollaboration()
  if (timer) clearInterval(timer)
  timer = undefined
  if (draftSaveTimer) clearTimeout(draftSaveTimer)
  if (pickSubmitTimer) clearTimeout(pickSubmitTimer)
  dirtyRecordIds.clear()
  clearedRecordPlayerIds.clear()
  closeConfirm(false)
  resetMatchState()
  void returnTo({ path: '/schedule', query: { notice: 'match-deleted' } })
}
onBeforeRouteLeave(() => {
  if (leavingToLobby) return true
  if (confirmDialog.value) {
    closeConfirm(false)
    return false
  }
  if (isFinalCorrection) exitFinalCorrection()
  else void exitToLobby()
  return false
})

function goTeamSelection() {
  if (leavingToLobby) return
  leavingToLobby = true
  return returnTo({
    path: '/TeamSelection',
    query: {
      matchId: route.query.matchId,
      date: route.query.date,
      time: route.query.time,
      league: route.query.league,
      round: route.query.round,
      stadium: route.query.stadium,
      home: home.value,
      away: away.value,
      // 입력 화면으로 들어올 때 사용한 팀/모드/진영/잔디 설정을 그대로 돌려준다.
      // 이 값들을 빼면 TeamSelection이 입력 중이던 팀/선수 배치를 잃은 것처럼 보일 수 있다.
      team: route.query.team ?? game.value.team,
      mode: route.query.mode ?? game.value.inputMode,
      side: route.query.side ?? game.value.side,
      grass: route.query.grass,
      lines: route.query.lines,
      role: game.value.participantRole,
    },
  })
}

async function finishHalf() {
  if (!isPrimary.value) {
    alert('주 분석관만 전반/후반을 종료할 수 있습니다.')
    return
  }
  if (halfFinishBusy.value) return
  if (!await askConfirm(`${half.value}을 종료하시겠습니까?`, '', `${half.value} 종료`)) return
  if (halfFinishBusy.value) return

  const wasPaused = paused.value
  const runningStatus = half.value === '전반' ? 'H1' : 'H2'
  const doneStatus = half.value === '전반' ? 'H1_done' : 'H2_done'

  halfFinishBusy.value = true
  if (timer) clearInterval(timer)
  timer = undefined
  // 아직 나가지 않은 자동 저장은 진행 중 상태(H1/H2)를 담고 있으므로 취소한다.
  if (draftSaveTimer) clearTimeout(draftSaveTimer)
  draftSaveTimer = undefined
  paused.value = true
  commitClockState(doneStatus)
  saveToStore()

  try {
    // Half completion is one shared mutation: lifecycle + the locally pending
    // ACT records commit together. The old checkpoint helper bypassed the
    // live state channel, so assistants could remain in the input screen even
    // though the primary had already left it.
    await saveLocal(game.value)
    const pendingRecords = records.value.filter(record => dirtyRecordIds.has(record.id))
    if (!await syncStateRecords(game.value, pendingRecords, [...clearedRecordPlayerIds])) {
      throw new Error(`${half.value} Draft를 Firestore에 저장하지 못했습니다. 네트워크 연결을 확인하고 다시 종료해 주세요.`)
    }
    // 종료 전에 대기열에 있던 H1/H2 상태 쓰기가 늦게 도착해도 서버(save_input_draft)가
    // lifecycle 후퇴를 거부하므로 여기서 협업 쓰기 대기열을 기다리지 않는다.
    goTeamSelection()
  } catch (error) {
    game.value.halfStatus = runningStatus
    if (wasPaused) {
      paused.value = true
      game.value.clockStartedAt = null
    } else {
      paused.value = false
      startTicking()
    }
    alert(error instanceof Error ? error.message : `${half.value} 종료 저장에 실패했습니다.`)
  } finally {
    halfFinishBusy.value = false
  }
}
</script>

<template>
  <div class="page">
    <div class="frameViewport">
      <div class="frame" :class="{ mirrored: game.mirrored }">
        <section class="left" :style="{ paddingBottom: (tableExpanded ? 380 : 222) + 'px' }">
          <div class="statBar">
            <button class="cardIcon" :class="{ on: cardOpen }" title="카드 입력" aria-label="카드 입력" @click="openCardPanel"><svg
                class="cardGlyph" viewBox="0 0 26 18" width="36" height="25" aria-hidden="true">
                <rect x="11" y="1.5" width="10" height="14" rx="2" fill="#e5484d" stroke="rgba(0,0,0,.35)" stroke-width=".8"
                  transform="rotate(14 16 8.5)" />
                <rect x="5" y="1.5" width="10" height="14" rx="2" fill="#f5c518" stroke="rgba(0,0,0,.35)" stroke-width=".8"
                  transform="rotate(-14 10 8.5)" />
              </svg></button>
            <button class="stat" :disabled="!isPrimary && !historyPinned && !editingId" @click="stepSeconds(-3)">-3</button>
            <button class="stat" :disabled="!isPrimary && !historyPinned && !editingId" @click="stepSeconds(-1)">-1</button>
            <div class="spacer" />
            <button class="stat" :disabled="!isPrimary && !historyPinned && !editingId" @click="stepSeconds(1)">+1</button>
            <button class="stat" :disabled="!isPrimary && !historyPinned && !editingId" @click="stepSeconds(3)">+3</button>
            <div ref="grassWrapRef" class="grassWrap">
              <button class="grassIcon" :class="{ on: grassOpen }" title="잔디 패턴" aria-label="잔디 패턴" @click="toggleGrass"><svg
                  class="grassGlyph" viewBox="0 0 28 20" width="32" height="23" aria-hidden="true">
                  <defs>
                    <clipPath id="grassIconClip"><rect x="1" y="1" width="26" height="18" rx="3" /></clipPath>
                  </defs>
                  <g clip-path="url(#grassIconClip)">
                    <rect x="1.00" y="1" width="3.7142857" height="18" fill="#7cb86a" /><rect x="4.71" y="1" width="3.7142857" height="18" fill="#5b9a4d" /><rect x="8.43" y="1" width="3.7142857" height="18" fill="#7cb86a" /><rect x="12.14" y="1" width="3.7142857" height="18" fill="#5b9a4d" /><rect x="15.86" y="1" width="3.7142857" height="18" fill="#7cb86a" /><rect x="19.57" y="1" width="3.7142857" height="18" fill="#5b9a4d" /><rect x="23.29" y="1" width="3.7142857" height="18" fill="#7cb86a" />
                  </g>
                  <rect x="1" y="1" width="26" height="18" rx="3" fill="none" stroke="rgba(255,255,255,.6)" stroke-width="1.1" />
                  <line x1="14" y1="1" x2="14" y2="19" stroke="rgba(255,255,255,.6)" stroke-width="1" />
                  <circle cx="14" cy="10" r="3.2" fill="none" stroke="rgba(255,255,255,.6)" stroke-width="1" />
                </svg></button>
              <div v-if="grassOpen" class="grassPop">
                <div class="popRow">
                  <span class="popLabel">패턴</span>
                  <div class="popOpts">
                    <button v-for="option in GRASS_PATTERNS" :key="option.value" type="button" class="popBtn"
                      :class="{ on: grassPattern === option.value }" :disabled="grassSaving"
                      @click="setMatchGrass(option.value, grassLines)">{{ option.label }}</button>
                  </div>
                </div>
                <div class="popRow">
                  <span class="popLabel">줄 수</span>
                  <div class="popOpts">
                    <button v-for="lines in GRASS_LINE_OPTIONS" :key="lines" type="button" class="popBtn"
                      :class="{ on: grassPattern !== 0 && grassLines === lines }" :disabled="grassSaving || grassPattern === 0"
                      @click="setMatchGrass(grassPattern, lines)">{{ lines }}줄</button>
                  </div>
                </div>
                <div class="popPreview" :style="{ background: grassBg }" />
                <p class="grassSource">{{ grassOverridden ? '이 경기만 적용' : '구장 기본값' }} · {{ grassLabel(grassPattern, grassLines) }}</p>
                <p v-if="grassError" class="grassErr" role="alert">{{ grassError }}</p>
                <div class="popActions">
                  <button v-if="grassOverridden" type="button" class="popReset" :disabled="grassSaving" @click="resetMatchGrass">구장 기본값으로</button>
                  <button type="button" class="popOk" @click="grassOpen = false">닫기</button>
                </div>
              </div>
            </div>
            <button class="swapIcon" :class="{ on: subOpen }" title="선수 교체" aria-label="선수 교체" @click="openSubPanel"><svg
                class="swapGlyph" viewBox="0 0 24 24" width="28" height="28" fill="none" stroke-width="2.2" stroke-linecap="round"
                stroke-linejoin="round" aria-hidden="true">
                <!-- 투입(위, 초록) / 퇴장(아래, 빨강) — 축구 교체 표시의 관례 -->
                <path d="M8 19.5V5" stroke="#5fbf7a" />
                <path d="M3.8 9.2 8 5l4.2 4.2" stroke="#5fbf7a" />
                <path d="M16 4.5V19" stroke="#e5484d" />
                <path d="M11.8 14.8 16 19l4.2-4.2" stroke="#e5484d" />
              </svg></button>
            <div class="clockCtrl">
              <button v-if="historyPinned" class="pauseBtn followLatestBtn" :disabled="!!editingId || !!playerPickFor" @click="followLatestRecords">최신으로</button>
              <button v-else-if="inputMode === '분석'" class="pauseBtn" :disabled="!isPrimary || isEditMode" :class="{ paused }"
                @click="togglePause">{{ paused ? '▶' : '❚❚' }}</button>            </div>
            <div v-if="inputMode !== '분석'" class="modeTag">실시간</div>
          </div>

          <!-- 스코어부터 기록실까지 한 장의 카드로 묶는다. 기록실(.table 등)은 .left 기준 absolute 라 카드 아래쪽은 기록실 테두리가 이어 그린다. -->
          <div class="matchCard">
          <!-- 카드 바깥을 한 겹 더 감싸는 테두리. 기록실 높이만큼 아래로 늘려 카드 전체를 두른다. -->
          <div class="matchCardOuter" :class="{ expanded: tableExpanded }" aria-hidden="true" />
          <div class="scoreBar">
            <div class="team" :class="{ mine: team === leftTeam }">{{ leftTeamName }}</div>
            <div class="score">{{ leftScore }}</div>
            <div class="halfBox">
              <div class="clockRow">
                <button class="timeStep" :disabled="!isPrimary && !historyPinned && !editingId"
                  @pointerdown.prevent="startTimeHold(-1, $event)" @pointerup="endTimeHold"
                  @pointercancel="stopTimeHold" @contextmenu.prevent>−</button>
                <div class="halfLabel" :class="{ on: half === '전반', clickable: isEditMode }" @click="selectHalf('전반')">
                  전반</div>
                <div class="clock" :class="{ paused, codeOn: codeView }" @pointerup="onClockTap">{{ displayClock }}</div>
                <div class="halfLabel" :class="{ on: half === '후반', clickable: isEditMode }" @click="selectHalf('후반')">
                  후반</div>
                <button class="timeStep" :disabled="!isPrimary && !historyPinned && !editingId"
                  @pointerdown.prevent="startTimeHold(1, $event)" @pointerup="endTimeHold"
                  @pointercancel="stopTimeHold" @contextmenu.prevent>+</button>
              </div>
            </div>
            <div class="score">{{ rightScore }}</div>
            <div class="team right" :class="{ mine: team === rightTeam }">{{ rightTeamName }}</div>
          </div>

          <div class="pitch" :style="pitchStyle" @pointerdown="clickPitch">
            <div class="lineHalf" />
            <div class="lineCircle" />
            <div class="boxL" />
            <div class="arcL" />
            <div class="goalNetL" />
            <div class="pkSpot pkSpotL" />
            <div class="boxR" />
            <div class="arcR" />
            <div class="goalNetR" />
            <div class="pkSpot pkSpotR" />
            <div class="corner cornerTL" />
            <div class="corner cornerBL" />
            <div class="corner cornerTR" />
            <div class="corner cornerBR" />
            <div v-if="cellRect" :key="flashKey" class="zoneHighlight" :style="cellRect" />
            <div v-if="infoCellRect" class="zoneHighlight editZoneHighlight" :style="infoCellRect" />
            <div v-if="infoMarkerPos" class="marker editMarker" :style="infoMarkerPos" />
            <div v-if="lastInputMarkerPos" class="marker" :style="lastInputMarkerPos" />
            <div v-if="pendingPos" :key="flashKey" class="marker pendingMarker"
              :style="{ left: pendingPos.x + '%', top: pendingPos.y + '%' }" />
          </div>

          <div v-if="rangeMode" class="rangeHint">{{ rangeEditingOpen ? '델타를 조절하거나 선택 구간을 삭제하세요' : (!rangeStartId ? '구간 시작 레코드를 탭하세요' : (!rangeEndId ? '구간 끝 레코드를 탭하세요' : '길게 눌러 이 구간을 수정하세요')) }}</div>
          <div v-if="rangeEditingOpen" class="rangeEditBar" @mousedown.stop @touchstart.stop>
            <span class="rangeEditLabel">{{ rangeDelta > 0 ? '+' : '' }}{{ rangeDelta }}초</span>
            <span class="rangeEditGroup">
              <button @click="stepRangeDelta(-10)">−10</button><button @click="stepRangeDelta(-1)">−1</button>
              <button @click="stepRangeDelta(1)">+1</button><button @click="stepRangeDelta(10)">+10</button>
            </span>
            <span class="rangeEditGroup">
              <button class="rangeApply" @click="applyRangeEdit">적용</button><button class="rangeDelete"
                @click="deleteRangeRecords">삭제</button><button class="rangeCancel" @click="cancelRangeEdit">취소</button><button
                class="rangeClose" @click="closeRangeMode">구간수정 닫기</button>
            </span>
          </div>
          </div>
          <div v-if="!tableShown" class="tableLoading" :class="{ expanded: tableExpanded }">서버 응답 중…</div>
          <div v-if="codeView && tableShown" class="codePanel" :class="{ expanded: tableExpanded }">
            <div ref="codeTableEl" class="codeTable">
              <div class="codeHead">
                <span>TIME</span><span>ACT</span><span>RES</span><span>AREA</span><span>POS-X</span><span>POS-Y</span><span>PLAYER</span>
              </div>
              <div v-for="r in codeRows" :key="r.id" class="codeRow">
                <span>{{ r.time }}</span><span>{{ r.act }}</span><span>{{ r.res }}</span><span>{{ r.area }}</span><span>{{ r.posX }}</span><span>{{ r.posY }}</span><span v-if="r.playerPending" class="codePending">null</span><span v-else>{{ r.player }}</span>
              </div>
            </div>
            <div ref="codeLogEl" class="codeLog">
              <div v-for="l in codeLogLines" :key="l.id" class="codeLogItem">
                <div class="codeLogHead">• {{ l.head }} <b>insert</b> record</div>
                <div class="codeLogJson">{{ l.json }}</div>
              </div>
            </div>
          </div>
          <div ref="tableEl" class="table" :class="{ expanded: tableExpanded, notShown: !tableShown || codeView }"
            @pointerdown.capture="closeOverlayPanelsOnOutsideTouch">
            <div class="thead">
              <span>No.</span><span>Time</span><span>Act</span><span>Result</span><span>Area</span><span>Player</span>
            </div>
            <div class="tbody">
              <div v-for="r in rows" :key="r.id" class="trow" :data-row-id="r.id"
                :class="{ pending: r.isDap, editing: editingId === r.id, peeking: peekId === r.id, rangeSel: rangeMode && rangeSelectedIds.has(r.id), rangeAnchor: rangeMode && r.id === rangeStartId && !rangeEndId, draft: r.draft, jumped: jumpedRowId === r.id || jumpedErrorIds.has(r.id), justEntered: justEnteredId === r.id }"
                @pointerdown="!r.draft && startPress(r.id, $event)" @pointerup="!r.draft && endPress(r.id, $event)"
                @pointermove="movePress" @pointercancel="cancelPress" @lostpointercapture="cancelPress" @contextmenu.prevent>
                <template v-if="editingId === r.id">
                  <!-- 수정 중에도 Act/Result/Area 가 보이도록 원래 줄을 그대로 두고, 시간 조정·적용/삭제/취소는 그 아래 줄에 둔다 -->
                  <div class="editInfoRow" @pointerdown.stop @click="cancelEdit">
                    <span class="noCell"><i v-if="r.edited" class="editedDot" />{{ r.no }}</span><span>{{ formatMatchClock(editSeconds, editClockHalf) }}</span><span>{{ editPreview?.act ?? r.act }}</span><span>{{
                      editPreview?.result ?? r.result }}</span><span>{{ editPreview?.area ?? r.area }}</span>
                    <span>
                      <button v-if="editPlayerEligible" class="playerBtn" :class="{ assigned: !!r.playerName }"
                        @click.stop="openPlayerPick(r.id)">{{ r.playerName || 'Select' }}</button>
                    </span>
                  </div>
                  <!-- 수정 중인 행의 빈 곳을 한 번 더 누르면 취소와 같이 수정모드를 닫는다 (버튼·숫자 위는 제외) -->
                  <div class="editTimeRow" @pointerdown.stop @click.self="cancelEdit">
                    <div class="editClock" @click.self="cancelEdit">
                      <span class="editUnit"><button class="editStep" @click.stop="stepEditMinute(-1)">−</button><b>{{
                        formatMatchMinute(editSeconds, editClockHalf) }}</b><button class="editStep"
                          @click.stop="stepEditMinute(1)">+</button></span>
                      <span class="editColon">:</span>
                      <span class="editUnit"><button class="editStep" @click.stop="stepEditSecond(-1)">−</button><b>{{
                        String(editSecond).padStart(2, '0') }}</b><button class="editStep"
                          @click.stop="stepEditSecond(1)">+</button></span>
                      <button class="editApply editApplyInline" @mousedown.stop @touchstart.stop
                        @click.stop="applyEdit">적용</button>
                      <button class="editDelete editDeleteInline" @mousedown.stop @touchstart.stop
                        @click.stop="deleteEdit">삭제</button>
                      <button class="editCancel editCancelInline" @mousedown.stop @touchstart.stop
                        @click.stop="cancelEdit">취소</button>
                    </div>
                  </div>
                </template>
                <template v-else>
                  <span class="noCell"><i v-if="r.edited" class="editedDot" />{{ r.no }}</span><span>{{ r.time }}</span><span>{{ r.act }}<small v-if="r.pk" class="pkTag">(PK)</small></span><span>{{ r.result
                  }}</span><span>{{ r.area }}</span>
                  <span>
                    <button v-if="r.isDap" class="playerBtn" :class="{ assigned: !!r.playerName }" @pointerdown.stop
                      @click.stop="openPlayerPick(r.id)">{{ r.playerName || 'Select'
                      }}</button>
                  </span>
                </template>
              </div>
            </div>
          </div>
        </section>

        <section class="right" :class="{ editing: !!editingId || !!pendingOuterResult || !!cardPlayerEditTarget || editingSubIndex !== null, sizeUp: sizeUp && !cardOpen && !subOpen && !playerPickFor }">
          <div v-if="editingId" class="editActions">
            <button class="editApply" @click="applyEdit">적용</button>
            <button class="editDelete" @click="deleteEdit">삭제</button>
            <button class="editCancel" @click="cancelEdit">취소</button>
          </div>
          <div v-else-if="pendingOuterResult && pendingShot?.id === pendingOuterResult.id" class="editActions">
            <button class="editApply" @click="confirmOuterPosition">적용</button>
            <button class="editCancel" @click="cancelOuterPosition">취소</button>
          </div>
          <!-- 카드 수정도 기록표 수정과 같은 자리(상단)에 적용·삭제·취소를 띄운다 -->
          <div v-else-if="cardPlayerEditTarget" class="editActions">
            <button class="editApply" @click="applyCardPlayerEdit">적용</button>
            <button class="editDelete" @click="deleteCardPlayerEdit">삭제</button>
            <button class="editCancel" @click="cancelCardPlayerEdit">취소</button>
          </div>
          <!-- 교체 수정도 같은 자리(상단)에 적용·삭제·취소를 띄운다 -->
          <div v-else-if="editingSubIndex !== null" class="editActions">
            <button class="editApply" :disabled="!canSubmitSub" @click="submitSub">적용</button>
            <button class="editDelete" @click="deleteEditingSub">삭제</button>
            <button class="editCancel" @click="cancelEditSub">취소</button>
          </div>
          <!-- 종료/복귀 액션. 일반 입력에서는 일시정지 여부와 관계없이 두 버튼을 항상 유지한다. -->
          <div v-if="!editingId && !pendingOuterResult && !cardPlayerEditTarget && editingSubIndex === null" class="finishControls">
            <div class="inputTriggerControl" role="group" aria-label="INPUT 입력 방식">
              <button type="button" :class="{ selected: inputTriggerMode === 'press' }"
                :aria-pressed="inputTriggerMode === 'press'" @click="setInputTriggerMode('press')">즉시 입력</button>
              <button type="button" :class="{ selected: inputTriggerMode === 'release' }"
                :aria-pressed="inputTriggerMode === 'release'" @click="setInputTriggerMode('release')">떼면 입력</button>
            </div>
            <!-- 최종 RAW 수정은 같은 자리에서 바로 반영하고 final 상태로 되돌린다. -->
            <template v-if="isFinalCorrection">
              <button class="lobbyExitBtn" :disabled="finalCorrectionBusy" @click="exitFinalCorrection">퇴장하기</button>
              <button class="finishBtn finalCorrectionDone" :class="{ isBusy: finalCorrectionBusy }" :disabled="finalCorrectionBusy"
                :aria-busy="finalCorrectionBusy" @click="completeFinalCorrection">
                <span v-if="finalCorrectionBusy" class="btnSpinner" aria-hidden="true"></span>
                {{ finalCorrectionBusy ? '저장 중...' : '수정 완료' }}
              </button>
            </template>
            <!-- 기존 half 수정 화면에서는 종료 상태를 바꾸지 않고 대기방으로만 복귀한다. -->
            <button v-else-if="isEditMode" class="finishBtn" @click="exitToLobby">대기방으로 나가기</button>
            <template v-else>
              <button class="lobbyExitBtn" @click="exitToLobby">대기방으로 나가기</button>
              <button class="finishBtn" :disabled="halfFinishBusy || !isPrimary" @click="finishHalf">{{ halfFinishBusy ?
                '저장 중...' : `${half} 종료` }}</button>
            </template>
          </div>

          <!-- 카드 입력·선수교체 제목은 각 입력창 안(.cardPanelTitle)에 둔다. 상단 버튼 줄과 겹치지 않도록
               h1 은 보이지 않게(editTitle) 자리만 잡아, 수정 전/후 입력창 크기가 같게 한다. -->
          <!-- 제목을 왼쪽에 두고 좌우 반전(⇄) 버튼은 제목 바로 오른쪽에 붙인다. -->
          <div class="titleRow">
            <h1 :class="{ editTitle: !!editingId || !!pendingOuterResult || cardOpen || subOpen }">{{
              !subOpen && playerPickFor ? '선수선택' : '' }}</h1>
            <div v-if="!editingId && !pendingOuterResult && !cardPlayerEditTarget && editingSubIndex === null" ref="mirrorWrapRef"
              class="mirrorWrap">
              <button class="mirrorIcon" :class="{ on: mirrorOpen, locked: mirrorLocked }" :disabled="mirrorLocked"
                @click="openMirrorPopup">⇄</button>
              <div v-if="mirrorOpen" class="mirrorPop">
                <div class="popRow">
                  <span class="popLabel">좌우 반전</span>
                  <div class="popOpts">
                    <button class="popBtn" :class="{ on: !pendingMirrored }" @click="pendingMirrored = false">기본</button>
                    <button class="popBtn" :class="{ on: pendingMirrored }" @click="pendingMirrored = true">반전</button>
                  </div>
                </div>
                <button class="popOk" @click="confirmMirror">확인</button>
              </div>
            </div>
            <button v-if="!editingId && !pendingOuterResult && !cardPlayerEditTarget && editingSubIndex === null"
              type="button" class="sizeUpToggle" :class="{ on: sizeUp, locked: mirrorLocked }" :disabled="mirrorLocked"
              :aria-pressed="sizeUp"
              @click="sizeUp = !sizeUp; sizeGoalDismissed = false">SIZE-UP</button>
            <div v-if="!editingId && !pendingOuterResult && !cardPlayerEditTarget && editingSubIndex === null" class="headerSaveStatus">
              <LiveRoomStatus compact :status="roomStatus" @accept-server="acceptServer" @keep-local="keepLocal" />
            </div>
          </div>

          <div v-if="cardOpen" class="cardPanel">
            <div class="cardPanelTitle">카드 입력</div>
            <div v-if="cardPlayerEditTarget" class="cardEditBar">
              <div class="cardEditTime">
                <button class="timeBtn" @click="bumpCardMinute(-1)">−</button>
                <strong>{{ formatMatchMinute(cardMinute * 60, cardEditingRecord?.half ?? halfCode) }}</strong>
                <button class="timeBtn" @click="bumpCardMinute(1)">＋</button>
                <b class="timeColon">:</b>
                <button class="timeBtn" @click="bumpCardSecond(-1)">−</button>
                <strong>{{ String(cardSecond).padStart(2, '0') }}</strong>
                <button class="timeBtn" @click="bumpCardSecond(1)">＋</button>
              </div>
            </div>
            <div class="cardTypes"><button :class="{ selected: cardTypeDisplay === 'Y' }" @click="setCardType('Y')">🟨
                경고</button><button :class="{ selected: cardTypeDisplay === 'R' }" @click="setCardType('R')">🟥
                퇴장</button>
            </div>
            <div class="cardPlayerGroups">
              <div class="cardPlayers">
                <button v-for="p in cardStarterSlots" :key="p.id"
                  :class="[p.p!.pos?.toLowerCase(), { selected: cardHighlightPlayer === game.assigned[p.id] }]"
                  @click="selectCardPlayer(game.assigned[p.id]!)"><strong>{{ p.p!.no }}</strong><span>{{ p.p!.name
                  }}</span><span v-if="isSubbedIn(p.id)" class="subDoneTag">In</span><span v-else-if="isSubbedOut(p.id)" class="subDoneTag">Out</span></button>
              </div>
              <template v-if="cardSubSlots.length">
                <div class="cardGroupLabel">후보</div>
                <div class="cardPlayers">
                  <button v-for="p in cardSubSlots" :key="p.id"
                    :class="[p.p!.pos?.toLowerCase(), { selected: cardHighlightPlayer === game.assigned[p.id] }]"
                    @click="selectCardPlayer(game.assigned[p.id]!)"><strong>{{ p.p!.no }}</strong><span>{{ p.p!.name
                    }}</span><span v-if="isSubbedIn(p.id)" class="subDoneTag">In</span><span v-else-if="isSubbedOut(p.id)" class="subDoneTag">Out</span></button>
                </div>
              </template>
            </div>
            <div class="cardHistory">
              <div class="cardHistHead">
                <span>Half</span><span>Time</span><span>Player</span><span>Card</span><span></span>
              </div>
              <div v-for="{ c, queue, index } in cardHistory" :key="`${queue ? 'q' : 'c'}${index}`" class="cardHistRow">
                <span>{{ subHalfLabel[c.half] }}</span><span>{{ formatMatchClock(c.seconds, c.half) }}</span><span class="histPlayer"><b
                    v-if="findPlayer(c.player)" class="histNo" :class="`pos${findPlayer(c.player)!.pos}`">{{
                      findPlayer(c.player)!.no }}</b>{{
                      findPlayer(c.player)?.name ?? '-' }}</span><span class="cardKind">{{ c.card === 'Y' ? '🟨 경고' : '🟥 퇴장' }}<template v-if="secondYellows.has(c)"> · 🟥 퇴장</template></span>
                <span class="cardRowActions">
                  <button class="cardRowEdit" @click="openCardPlayerEdit(queue, index)">수정</button>
                  <button class="cardRowCancel" @click="queue ? removeQueuedCard(index) : removeCard(index)">삭제</button>
                </span>
              </div>
            </div>
            <!-- 선수교체 패널과 같은 하단 버튼(Close · 목록추가) — 패널 맨 아래에 붙는다 -->
            <div class="subActions">
              <button class="subCancel" @click="cancelCards">Close</button>
              <button v-if="!cardPlayerEditTarget" class="subQueue" :disabled="cardPlayer === null"
                @click="queueCard">목록추가</button>
            </div>
          </div>

          <!-- 선수교체: 선수선택과 마찬가지로 액트 입력창 자리에서 UI 를 전환한다.
             경기장·기록표(왼쪽)는 그대로 보여야 하므로 화면을 덮지 않는다. -->
          <div v-if="subOpen" class="group subGroup" :class="{ editingSub: editingSubIndex !== null }">
            <div class="cardPanelTitle">선수교체</div>
            <!-- 교체 시각은 히스토리에서 '수정'을 눌렀을 때만 고친다. 새 교체는 상단 경기 시계 시각으로 들어간다. -->
            <div v-if="editingSubIndex !== null" class="cardEditBar">
              <div class="cardEditTime">
                <button class="timeBtn" @click="bumpSubMinute(-1)">−</button>
                <strong>{{ formatMatchMinute(subTotalSeconds, subRecordHalf) }}</strong>
                <button class="timeBtn" @click="bumpSubMinute(1)">＋</button>
                <b class="timeColon">:</b>
                <button class="timeBtn" @click="bumpSubSecond(-1)">−</button>
                <strong>{{ String(subSecond).padStart(2, '0') }}</strong>
                <button class="timeBtn" @click="bumpSubSecond(1)">＋</button>
              </div>
            </div>

            <div class="subCols">
              <div class="subSection">
                <div class="subColHead" :class="{ selected: subOutSlot !== null }"><span>선발</span></div>
                <div class="subGrid">
                  <button v-for="s in subOutSlots" :key="s.id" class="subCard"
                    :class="[`pos${s.p!.pos}`, { out: subOutSlot === s.id }]" @click="pickSubOut(s.id)">
                    <span class="subNo">{{ s.p!.no }}</span>
                    <span class="subName">{{ s.p!.name }}</span>
                    <span v-if="isSubbedIn(s.id)" class="subDoneTag">In</span>
                  </button>
                </div>
              </div>

              <div class="subSection">
                <div class="subColHead" :class="{ selected: subInSlot !== null }"><span>후보</span></div>
                <div class="subGrid">
                  <button v-for="s in subInSlots" :key="s.id" class="subCard"
                    :class="[`pos${s.p!.pos}`, { in: subInSlot === s.id, done: isSubbedOut(s.id) }]"
                    :disabled="isSubbedOut(s.id)" @click="pickSubIn(s.id)">
                    <span class="subNo">{{ s.p!.no }}</span>
                    <span class="subName">{{ s.p!.name }}</span>
                    <span v-if="isSubbedOut(s.id)" class="subDoneTag">Out</span>
                  </button>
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
              <div v-if="!game.subs.length" class="subHistEmpty">교체 기록이 없습니다.</div>
              <div v-for="(s, i) in game.subs" v-else :key="i" class="subHistRow"
                :class="{ editing: editingSubIndex === i }" @click="onSubHistRowClick(i)">
                <span class="hHalf">{{ subHalfLabel[s.half] }}</span>
                <span class="hTime">{{ formatMatchClock(s.seconds, s.half) }}</span>
                <span class="hP inP histPlayer"><b v-if="findPlayer(s.inPlayer)" class="histNo">{{
                  findPlayer(s.inPlayer)!.no }}</b>{{ findPlayer(s.inPlayer)?.name ?? '-' }}</span>
                <span class="hP outP histPlayer"><b v-if="findPlayer(s.outPlayer)" class="histNo">{{
                  findPlayer(s.outPlayer)!.no }}</b>{{ findPlayer(s.outPlayer)?.name ?? '-' }}</span>
                <span class="hAct">
                  <button v-if="editingSubIndex === i" class="subUndo subEditCancel"
                    @click.stop="cancelEditSub">취소</button>
                  <template v-else>
                    <button class="cardRowEdit" @click.stop="onSubHistAction(() => editSub(i))">수정</button>
                    <button class="cardRowCancel" @click.stop="onSubHistAction(() => undoSub(i))">삭제</button>
                  </template>
                </span>
              </div>
            </div>

            <div class="subActions">
              <button class="subCancel" @click="closeSubPanel">Close</button>
              <button v-if="editingSubIndex === null" class="subQueue" :disabled="!canSubmitSub"
                @click="submitSub">목록추가</button>
            </div>
          </div>

          <template v-else-if="!cardOpen && !subOpen && !playerPickFor">
            <div class="group kickGroup">
              <div v-if="!sizeUp" class="groupTitle">CID-INPUT(Kick)</div>
              <div class="kickGrid">
                <button v-for="a in kickActs" :key="a.k" class="actBtn kickPrimary"
                  :class="[`kick-${a.k.toLowerCase()}`, { on: activeAct === a.k, available: !!pendingPos && activeAct !== a.k, recent: recentTapKey === a.k, pressing: pressingKey === a.k }]"
                  @pointerdown="pressStart(a.k, $event, () => clickAct(a.k, false))" @pointermove="pressMove"
                  @pointerup="pressEnd(a.k, $event)" @pointercancel="pressCancel" @lostpointercapture="pressCancel"
                  @click="pressKeyboard($event, () => clickAct(a.k, false))"
                  @contextmenu.prevent><b>{{ a.k }}</b><span>{{ a.label }}</span></button>
                <div class="stacked">
                  <button v-for="a in kickActs2" :key="a.k" class="actBtn small"
                    :class="{ on: activeAct === a.k, available: !!pendingPos && activeAct !== a.k, recent: recentTapKey === a.k, pressing: pressingKey === a.k }"
                    @pointerdown="pressStart(a.k, $event, () => clickAct(a.k, false))" @pointermove="pressMove"
                    @pointerup="pressEnd(a.k, $event)" @pointercancel="pressCancel" @lostpointercapture="pressCancel"
                    @click="pressKeyboard($event, () => clickAct(a.k, false))"
                    @contextmenu.prevent><b>{{ a.k }}</b><span>{{ a.label }}</span></button>
                </div>
                <button v-for="a in kickResultActs" :key="a.k" class="actBtn kickResult"
                  :class="[`kick-${a.k.toLowerCase()}`, { on: activeResult === a.k, recent: recentTapKey === a.k, pressing: pressingKey === a.k }]"
                  @pointerdown="pressStart(a.k, $event, () => clickResult(a.k as 'X' | 'B'))" @pointermove="pressMove"
                  @pointerup="pressEnd(a.k, $event)" @pointercancel="pressCancel" @lostpointercapture="pressCancel"
                  @click="pressKeyboard($event, () => clickResult(a.k as 'X' | 'B'))"
                  @contextmenu.prevent><b>{{ a.k }}</b><span class="divider">|</span><span>{{ a.label
                  }}</span></button>
              </div>
            </div>

            <div class="group shootingGroup">
              <div v-if="!sizeUp" class="groupTitle">CID-INPUT(Shooting)</div>
              <div class="shootGrid">
                <button v-for="a in shootActs" :key="a.k" class="actBtn"
                  :class="{ on: activeAct === a.k, available: !!pendingPos && activeAct !== a.k, recent: recentTapKey === a.k, pressing: pressingKey === a.k }"
                  @pointerdown="pressStart(a.k, $event, () => commitShootAct(a.k))" @pointermove="pressMove"
                  @pointerup="pressEnd(a.k, $event)" @pointercancel="pressCancel" @lostpointercapture="pressCancel"
                  @click="pressKeyboard($event, () => commitShootAct(a.k))"
                  @contextmenu.prevent><b>{{ a.k }}</b><span>{{ a.label }}</span></button>
              </div>

              <div v-if="!sizeUp || isEditMode || editingId || pendingOuterResult || cardPlayerEditTarget || editingSubIndex !== null" class="liveRoomGap" :class="{ menuOpen: shootMenuOpen || errorTimeMenuOpen }">
                <!-- 슈팅 기록 바로가기(왼쪽 끝): 고르면 기록표가 그 행으로 스크롤된다 -->
                <div v-if="isEditMode" ref="shootMenuEl" class="shootJump">
                    <button class="scoreTool shootJumpBtn" :class="{ on: shootMenuOpen }" :disabled="!shootRows.length"
                      @click="errorTimeMenuOpen = false; shootMenuOpen = !shootMenuOpen">
                      {{ shootRows.length ? `슈팅 기록 ${shootRows.length}` : '슈팅 기록 없음' }}<i class="caret">▾</i>
                    </button>
                    <div v-if="shootMenuOpen" class="shootMenu">
                      <button v-for="(s, i) in shootRows" :key="s.id" class="shootItem" :class="{ isGoal: s.result === 'GOAL' }"
                        @click="jumpToShoot(s.id)">
                        <span class="shootNo">{{ i + 1 }}</span>
                        <span class="shootTime">{{ s.time }}<small v-if="s.isDtp" class="shootDtp">(DTP)</small></span>
                        <span class="shootAct" :class="{ pk: s.pk }">{{ s.pk ? 'PK' : s.act }}</span>
                        <span class="shootRes">{{ s.result === 'GOAL' ? 'G' : s.result }}</span>
                      </button>
                    </div>
                </div>
                <div v-if="isEditMode" ref="errorTimeMenuEl" class="shootJump">
                  <button class="scoreTool shootJumpBtn" :class="{ on: errorTimeMenuOpen }" :disabled="!errorTimeRows.length"
                    @click="shootMenuOpen = false; errorTimeMenuOpen = !errorTimeMenuOpen">
                    Error-Time {{ errorTimeRows.length }}<i class="caret">▾</i>
                  </button>
                  <div v-if="errorTimeMenuOpen" class="shootMenu errorTimeMenu">
                    <button v-for="item in errorTimeRows" :key="item.seconds" class="shootItem errorTimeItem"
                      @click="jumpToErrorTime(item.ids)">
                      <span class="shootTime">{{ halfCode }} {{ item.time }}</span>
                      <span class="errorTimeNos">No. {{ item.nos.join(', ') }}</span>
                    </button>
                  </div>
                </div>
                <LiveRoomStatus v-if="editingId || pendingOuterResult || cardPlayerEditTarget || editingSubIndex !== null" compact :status="roomStatus" @accept-server="acceptServer" @keep-local="keepLocal" />
                <!-- 수정 화면의 기록 더보기·구간 수정은 골대 위에 둔다 (스코어바에 두면 팀 이름이 밀려나고, 경기장 아래에 두면 코너 위치 입력과 겹친다) -->
                <!-- 실시간 입력 중에도 같은 자리에서 구간 수정을 쓴다(SIZE-UP 에서는 이 줄이 숨겨진다) -->
                <div class="editTools">
                  <button v-if="isEditMode" class="scoreTool" :class="{ on: tableExpanded }"
                    @click="tableExpanded = !tableExpanded">{{ tableToggleLabel }}</button>
                  <button class="scoreTool" :class="{ on: rangeMode }" @click="toggleRangeMode">구간 수정</button>
                </div>
              </div>

              <div class="goalContainer" :class="{ goalOverlay: sizeUp, hiddenGoal: sizeUp && (!sizeGoalActive || sizeGoalDismissed) }">
              <button v-if="sizeUp" type="button" class="closeGoalOverlay" aria-label="골대 닫기" @click="sizeGoalDismissed = true">✕</button>
              <div class="goal" :class="{ active: pendingShot !== null || isEditingShoot }">
                <button type="button" class="goalZone goalMissButton hx" @pointerdown="selectOuterMiss('HX')">HX</button>
                <div class="goalZone goalAimZone h" @pointerdown="clickOuterZone($event, 'H')">H</div>
                <button type="button" class="goalZone goalMissButton lx" @pointerdown="selectOuterMiss('LX')">LX</button>
                <div class="goalZone goalAimZone l" @pointerdown="clickOuterZone($event, 'L')">L</div>
                <button type="button" class="goalZone goalMissButton rx" @pointerdown="selectOuterMiss('RX')">RX</button>
                <div class="goalZone goalAimZone r" @pointerdown="clickOuterZone($event, 'R')">R</div>
                <div class="hxDivider" aria-hidden="true" />
                <div class="meterGuide" aria-hidden="true" />
                <div class="goalFrame" @pointerdown="clickGoalFrame">
                  <div class="goalZone goalCenter" aria-hidden="true" />
                </div>
                <div v-if="infoGoalPos && !pendingFramePos && !pendingOuterScreenPos" class="marker editMarker"
                  :style="infoGoalPos" />
                <div v-if="pendingOuterScreenPos" class="marker editMarker" :style="pendingOuterScreenPos" />
                <div v-if="pendingFrameScreenPos" class="marker editMarker" :style="pendingFrameScreenPos" />
              </div>
              <div class="goalResultButtons" :class="{ active: pendingShot !== null || isEditingShoot }">
                <button class="goalResultBtn resB" @pointerdown="confirmGoalFrame('B')">B</button>
                <button class="goalResultBtn resGoal" @pointerdown="confirmGoalFrame('GOAL')">GOAL</button>
                <button class="goalResultBtn resX" @pointerdown="confirmGoalFrame('X')">X</button>
              </div>
              </div>
            </div>

          </template>

          <!-- 선수선택: PPT 대로 액트 입력창 자리에서 UI 를 전환한다 -->
          <div v-if="!cardOpen && !subOpen && playerPickFor" class="group pickGroup">
            <div class="pickField">
              <div class="pickOutfield">
                <button v-for="area in outfieldPickAreas" :key="area.player.playerId" class="jersey pickTarget"
                  :class="{ on: pickedPlayerId === area.player.playerId }"
                  :style="{ left: area.left + '%', top: area.top + '%', width: area.width + '%', height: area.height + '%' }"
                  :disabled="area.player.out || isPickGone(area.player.playerId)" @click="pickPlayer(area.player.playerId)">
                  <span class="shirtWrap"><span class="shirt">{{ area.player.no }}</span><span v-if="area.player.out"
                    class="shirtTag outTag">Out</span><span v-else-if="pickSubbedIn.has(area.player.playerId)"
                    class="shirtTag">In</span><i v-if="pickCardMark(area.player.playerId)" class="cardMark"
                    :class="pickCardMark(area.player.playerId)!" /></span>
                  <span class="jname">{{ area.player.name }}</span>
                </button>
              </div>
              <div class="pickGoalkeeperRow">
                <button class="pickLineBtn pickReset" @click="resetPlayerPick">Reset</button>
                <button v-if="pickGoalkeeper" class="jersey goalkeeperTarget"
                  :class="{ on: pickedPlayerId === pickGoalkeeper.playerId }"
                  :disabled="pickGoalkeeper.out || isPickGone(pickGoalkeeper.playerId)" @click="pickPlayer(pickGoalkeeper.playerId)">
                  <span class="shirtWrap"><span class="shirt">{{ pickGoalkeeper.no }}</span><span v-if="pickGoalkeeper.out" class="shirtTag outTag">Out</span><span v-else-if="pickSubbedIn.has(pickGoalkeeper.playerId)" class="shirtTag">In</span>
                    <i v-if="pickCardMark(pickGoalkeeper.playerId)" class="cardMark" :class="pickCardMark(pickGoalkeeper.playerId)!" /></span>
                  <span class="jname">{{ pickGoalkeeper.name }}</span>
                </button>
                <span v-else />
                <div class="pickLineTools">
                  <button class="pickLineBtn pickSubmitToggle" :class="{ on: pickSubmitOn }" @click="togglePickSubmit">
                    Submit<br>{{ pickSubmitOn ? 'ON' : 'OFF' }}
                  </button>
                  <button class="pickLineBtn pickSwapToggle" :class="{ on: pickSwapView }"
                    @click="togglePickSwapView">
                    <span class="swapSub">교체 선수창</span><br>{{ pickSwapView ? 'OUT' : 'IN' }} 선수 보기
                  </button>
                </div>
              </div>
            </div>
            <div v-if="pickRowPlayers.length || pickOwnGoalAllowed" class="pickSubs">
              <span class="pickSubsLabel">교체<br>{{ pickSwapView ? 'IN' : 'OUT' }}</span>
              <button v-for="p in pickRowPlayers" :key="p.playerId" class="jersey subJersey"
                :class="{ on: pickedPlayerId === p.playerId }" :disabled="isPickGone(p.playerId)"
                @click="pickPlayer(p.playerId)">
                <span class="shirtWrap"><span class="shirt">{{ p.no }}</span><span v-if="p.tag === 'IN' && !pickSwapView"
                    class="shirtTag">In</span><i v-if="pickCardMark(p.playerId)" class="cardMark"
                    :class="pickCardMark(p.playerId)!" /></span>
                <span class="jname">{{ p.name }}</span>
              </button>
              <button v-if="pickOwnGoalAllowed" class="pickOwnBtn" :class="{ on: pickedPlayerId === 'OWN' }"
                @click="pickPlayer('OWN')">OWN<span>자책골</span></button>
            </div>
            <div class="pickActions">
              <button class="pickCancel" @click="cancelPlayerPick">Cancel</button>
              <button class="pickSubmit" :disabled="!pickedPlayerId" @click="submitPlayer">Submit</button>
            </div>
          </div>
        </section>

      </div>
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
  background: #1b1f24;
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
  background: #23262b;
  color: #ddd
}

.confirmOk {
  border: 1px solid #f0b429;
  background: #f0b429;
  color: #191919
}

.confirmCancel:active {
  background: #2e3238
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
  margin: 0 auto;
  box-sizing: border-box;
  padding: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  background: #0b0f17
}

.frameViewport {
  position: relative;
  flex: 0 0 auto;
  width: 1280px;
  height: 800px;
  overflow: hidden;
  box-shadow: 0 14px 44px rgba(0, 0, 0, .55)
}

.frame {
  position: absolute;
  left: 0;
  top: 0;
  width: 1280px;
  height: 800px;
  display: grid;
  grid-template-columns: 712.6641px 567.3359px;
  overflow: hidden;
  border: 1px solid rgba(255, 255, 255, .1)
}

/* 좌우 반전: 컨테이너만 뒤집고(rtl) 자식 각각은 다시 정방향(ltr)으로 되돌려 내부 내용은 그대로 둔 채
   left/right 두 섹션의 위치만 맞바꾼다. DOM 순서·기존 코드는 전혀 안 건드린다. */
.frame.mirrored {
  direction: rtl
}

.frame.mirrored>section {
  direction: ltr
}

.left {
  position: relative;
  min-width: 0;
  background: #1b1e22;
  display: flex;
  flex-direction: column;
  padding-bottom: 210px
}

/* 스코어·경기장·구간 수정 줄을 감싸는 카드 윗부분. 아래 테두리는 기록실이 이어 그린다. */
.matchCard {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  position: relative;
  margin: 10px 12px 0;
  border: 1px solid rgba(255, 255, 255, .14);
  border-bottom: 0;
  border-radius: 10px 10px 0 0;
  background: #1f2329
}

/* 바깥 테두리: 카드에서 4px 떨어진 한 겹 더. 아래쪽은 기록실 높이(198 / 펼침 356px)만큼 내려간다. */
.matchCardOuter {
  position: absolute;
  top: -6px;
  left: -6px;
  right: -6px;
  bottom: -203px;
  border: 1px solid rgba(255, 255, 255, .1);
  border-radius: 15px;
  pointer-events: none
}

.matchCardOuter.expanded {
  bottom: -361px
}

.statBar {
  position: relative;
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-bottom: 1px solid rgba(255, 255, 255, .08)
}

.cardIcon {
  font-size: 18px
}

.cardRowActions {
  display: flex;
  gap: 16px;
  justify-content: flex-end
}

.cardRowCancel {
  padding: 5px 11px;
  border: 1px solid rgba(255, 255, 255, .2);
  border-radius: 4px;
  background: rgba(255, 255, 255, .06);
  color: rgba(255, 255, 255, .7);
  font-size: 12px
}

.cardRowEdit {
  padding: 5px 11px;
  border: 1px solid rgba(240, 180, 41, .5);
  border-radius: 4px;
  background: rgba(240, 180, 41, .1);
  color: #f0b429;
  font-size: 12px
}

.cardHistHead,
.cardHistRow {
  display: grid;
  /* Player 칸이 남는 폭을 다 먹으면 Half/Time/Player 가 왼쪽에 몰려 보이므로 Card 칸과 나눠 갖는다. */
  grid-template-columns: 48px 54px minmax(0, 1.4fr) minmax(max-content, 1fr) 124px;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  font-size: 13px
}

/* "🟨 경고 · 🟥 퇴장"이 두 줄로 꺾이지 않게 한다. */
.cardKind {
  white-space: nowrap
}

/* 긴 선수 이름은 칸을 넘치지 않고 한 줄에서 말줄임(…)으로 자른다. */
.cardHistRow .histPlayer {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis
}

.cardHistHead {
  background: #1b2130;
  color: rgba(255, 255, 255, .45);
  font-weight: 600
}

.cardHistRow {
  border-top: 1px solid rgba(255, 255, 255, .06)
}

.cardGroupLabel {
  font-size: 10px;
  font-weight: 700;
  color: rgba(255, 255, 255, .4);
  line-height: 1;
  margin-top: 4px;
  padding-top: 6px;
  border-top: 1px solid rgba(255, 255, 255, .08)
}

.cardIcon {
  border: 1px solid rgba(255, 255, 255, .15);
  background: transparent;
  color: #fff;
  border-radius: 4px;
  cursor: pointer;
  width: 48px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  line-height: 1;
  padding: 0
}

.cardIcon.on {
  background: rgba(240, 180, 41, .2);
  border-color: #f0b429
}

.cardIcon .cardGlyph {
  display: block
}

.cardPlayers button {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  min-height: 0;
  overflow: hidden
}

.cardPlayers button strong {
  font-size: 25px;
  line-height: 1;
  font-weight: 900
}

.cardPlayers button span {
  font-size: 13px;
  color: rgba(255, 255, 255, .65);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%
}

/* In/Out 태그는 이름 글자(12px)를 따라 커지지 않게 기존 크기 유지 */
.cardPlayers button .subDoneTag {
  font-size: 10px
}

.cardPlayers button.gk strong {
  color: rgba(255, 255, 255, .65)
}

.cardPlayers button.fw strong {
  color: #5fb8c9
}

.cardPlayers button.mf strong {
  color: #d98671
}

.cardPlayers button.df strong {
  color: #93b56a
}

.cardPanel {
  position: relative;
  flex: 1;
  min-height: 0;
  box-sizing: border-box;
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  border: 1px solid rgba(255, 255, 255, .12);
  background: rgba(0, 0, 0, .18);
  border-radius: 6px;
  animation: pickGroupSlideIn .28s cubic-bezier(.22, .8, .3, 1) both
}

.cardPanelTitle {
  text-align: center;
  color: #fff;
  font-size: 16px;
  font-weight: 800
}

.cardTypes {
  display: flex;
  gap: 8px
}

.cardTypes button {
  flex: 1;
  padding: 6px;
  border: 1px solid rgba(255, 255, 255, .2);
  border-radius: 4px;
  background: rgba(255, 255, 255, .06);
  color: #fff
}

.cardTypes .selected {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .2)
}

.cardEditBar {
  display: flex;
  flex-direction: column;
  gap: 8px
}

.cardEditTime {
  display: flex;
  align-items: center;
  justify-content: center;
  align-self: stretch;
  /* 패널 너비만큼 넓혀서 −/＋ 를 누르기 쉽게 한다 */
  gap: 16px;
  padding: 5px 10px;
  background: rgba(255, 255, 255, .04);
  border: 1px solid rgba(255, 255, 255, .12);
  border-radius: 8px
}

.timeBtn {
  flex: 1;
  max-width: 52px;
  height: 28px;
  padding: 0;
  border: 1px solid rgba(255, 255, 255, .12);
  border-radius: 6px;
  background: rgba(255, 255, 255, .06);
  color: rgba(255, 255, 255, .7);
  font-size: 16px;
  line-height: 1;
  cursor: pointer
}

.timeBtn:active {
  background: rgba(240, 180, 41, .2);
  color: #f0b429
}

.cardEditTime strong {
  min-width: 28px;
  text-align: center;
  font-family: ui-monospace, monospace;
  font-size: 16px;
  font-weight: 700;
  color: #f0b429
}

.timeColon {
  margin: 0 2px;
  color: rgba(255, 255, 255, .3);
  font-weight: 400
}

.cardPlayerGroups {
  flex: 0 0 auto;
  display: flex;
  flex-direction: column;
  gap: 4px
}

.cardPlayers {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  grid-auto-rows: 72px;
  gap: 6px
}

.cardPlayers button {
  padding: 4px 3px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .04);
  color: #ddd;
  border-radius: 4px;
  font-size: 12px
}

.cardPlayers button.selected {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .15)
}

.cardHistory {
  flex: 1;
  min-height: 150px;
  max-height: 280px;
  overflow: auto;
  padding: 6px;
  border: 1px solid rgba(255, 255, 255, .1);
  font-size: 11px;
  color: rgba(255, 255, 255, .7);
  line-height: 1.7
}

.stat {
  height: 40px;
  min-width: 48px;
  padding: 0 12px;
  font-size: 17px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .06);
  color: #ddd;
  font-weight: 800;
  cursor: pointer
}

.spacer {
  flex: 1
}

.grassIcon,
.swapIcon {
  width: 48px;
  height: 40px;
  display: grid;
  place-items: center;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .06);
  color: #ddd;
  font-size: 19px;
  line-height: 1;
  padding: 0;
  cursor: pointer
}

.grassIcon.on {
  border-color: #f0b429;
  color: #f0b429;
  background: rgba(240, 180, 41, .18)
}

.grassIcon .grassGlyph {
  display: block
}

.grassSwatch {
  width: 28px;
  height: 18px;
  border-radius: 3px;
  background: repeating-linear-gradient(90deg, #9ccc65 0 4px, #4caf50 4px 8px)
}

.grassWrap {
  position: relative
}

.grassPop {
  position: absolute;
  z-index: 30;
  top: 50px;
  right: 0;
  width: 268px;
  padding: 14px;
  border-radius: 10px;
  border: 1px solid rgba(255, 255, 255, .10);
  background: #1a1d22;
  box-shadow: 0 16px 44px rgba(0, 0, 0, .55);
  display: flex;
  flex-direction: column;
  gap: 14px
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

.grassPop .popRow {
  display: flex;
  flex-direction: column;
  gap: 8px
}

.grassPop .popLabel {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .02em;
  color: rgba(255, 255, 255, .55)
}

/* 잔디 팝업 전용 — 선택 막대: 하나의 둥근 틀 안에 칸들이 이어져 있고, 선택된 칸만 강조된다 */
.grassPop .popOpts {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 3px;
  padding: 3px;
  border-radius: 9px;
  background: rgba(255, 255, 255, .06)
}

.grassPop .popBtn {
  height: 32px;
  border-radius: 7px;
  border: none;
  background: transparent;
  color: rgba(255, 255, 255, .72);
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  padding: 0;
  transition: background .12s, color .12s
}

.grassPop .popBtn.on {
  background: rgba(240, 180, 41, .18);
  box-shadow: inset 0 0 0 1px rgba(240, 180, 41, .5);
  color: #f5c24a
}

.grassPop .popBtn:disabled {
  opacity: .35;
  cursor: not-allowed
}

.grassPop .popPreview {
  height: 36px;
  border-radius: 7px;
  border: 1px solid rgba(255, 255, 255, .12)
}

.grassPop .popOk {
  height: 36px;
  border-radius: 8px;
  border: none;
  background: #f0b429;
  color: #191919;
  font-weight: 800;
  font-size: 13px;
  cursor: pointer
}

.grassPop .popBtn { height: 40px; font-size: 13px }
.grassPop .popBtn:active:not(:disabled) { background: rgba(255, 255, 255, .1) }
.grassSource { margin: 0; color: rgba(255, 255, 255, .7); font-size: 13px; font-weight: 700 }
.grassErr { margin: 0; color: #ff8a8a; font-size: 12px }
.popActions { display: flex; gap: 8px }
.popActions .popOk { flex: 1; height: 40px; font-size: 14px }
.popReset { flex: 1; height: 40px; border-radius: 8px; border: 1px solid rgba(255, 255, 255, .18); background: transparent; color: rgba(255, 255, 255, .8); font-size: 13px; font-weight: 700; cursor: pointer }
.popReset:active:not(:disabled) { background: rgba(255, 255, 255, .1) }
.popReset:disabled { opacity: .4; cursor: default }

.scoreBar {
  flex: 0 0 auto;
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(120px, 1fr) 27px auto 27px minmax(150px, 1fr);
  align-items: center;
  gap: 10px;
  padding: 5px 14px;
  border-bottom: 1px solid rgba(255, 255, 255, .08)
}

.scoreTool {
  height: 30px;
  padding: 0 12px;
  border: 1px solid rgba(240, 180, 41, .45);
  border-radius: 4px;
  background: #20242b;
  color: #f0b429;
  font-size: 11px;
  font-weight: 800;
  white-space: nowrap;
  cursor: pointer
}

.scoreTool:active,
.scoreTool.on {
  background: rgba(240, 180, 41, .2)
}

.team {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #eee;
  font-weight: 800;
  font-size: 15px
}

.team.right {
  text-align: right
}

.team.mine {
  color: #f0b429
}

.score {
  color: #fff;
  font-weight: 900;
  font-size: 22px;
  min-width: 22px;
  text-align: center
}

.halfBox {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  background: #111417;
  border: 1px solid rgba(255, 255, 255, .1);
  border-radius: 6px;
  padding: 4px 21px
}

.clockRow {
  display: flex;
  align-items: center;
  gap: 12px
}

.timeStep {
  width: 40px;
  height: 36px;
  border-radius: 3px;
  border: 1px solid rgba(255, 255, 255, .3);
  background: rgba(255, 255, 255, .1);
  color: rgba(255, 255, 255, .6);
  font-size: 17px;
  font-weight: 900;
  line-height: 1;
  cursor: pointer;
  display: grid;
  place-items: center;
  padding: 0
}

.timeStep {
  touch-action: none;
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none
}

.timeStep:active:not(:disabled) {
  background: rgba(240, 180, 41, .15);
  border-color: #f0b429;
  color: #f0b429
}

.halfLabel {
  font-size: 11px;
  color: rgba(255, 255, 255, .35);
  font-weight: 800;
  /* 전/반 을 세로로 한 글자씩 쌓는다 */
  writing-mode: vertical-rl;
  text-orientation: upright;
  letter-spacing: 1px;
  line-height: 1
}

.halfLabel.on {
  color: #f0b429
}

.halfLabel.clickable {
  cursor: pointer;
  padding: 2px 4px;
  border-radius: 3px
}

.halfLabel.clickable:hover {
  background: rgba(240, 180, 41, .15)
}

.clock {
  font-family: monospace;
  font-size: 24px;
  color: #f0b429;
  font-weight: 800
}

.clock.paused {
  color: rgba(255, 255, 255, .4)
}

/* 두 번 터치로 코드 보기를 켜고 끈다. 브라우저 더블탭 확대·글자 선택을 막는다. */
.clock {
  touch-action: manipulation;
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none
}

/* 외부 노출용 코드 보기: 기록표 자리를 표 60% + JSON 로그 40%로 나눠 쓴다. */
.codePanel {
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 24px;
  border: 1px solid rgba(255, 255, 255, .14);
  border-radius: 0 0 10px 10px;
  background: #1f2329;
  height: 198px;
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  border-top: 1px solid rgba(255, 255, 255, .08);
  background: #14161b;
  font-family: ui-monospace, Consolas, monospace;
  z-index: 1
}

.codePanel.expanded {
  height: 356px
}

.codeTable {
  overflow-y: auto;
  padding-bottom: 10px;
  border-right: 1px solid rgba(255, 255, 255, .1)
}

.codeHead,
.codeRow {
  display: grid;
  grid-template-columns: 1.5fr .6fr .6fr .6fr 1.1fr 1.1fr 1.3fr;
  gap: 2px;
  padding: 0 6px
}

.codeHead span,
.codeRow span {
  min-width: 0;
  text-align: center;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap
}

.codeHead {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #1f232b;
  color: #3fd8c2;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: .04em;
  padding-top: 8px;
  padding-bottom: 8px
}

.codeRow {
  color: #e6e6e6;
  font-size: 12px;
  line-height: 30px;
  border-bottom: 1px solid rgba(255, 255, 255, .05)
}

.codeRow span.codePending {
  color: rgba(240, 180, 41, .55);
  font-style: italic
}

.codeRow span:first-child {
  color: #f0b429;
  font-weight: 700
}

.codeLog {
  overflow-y: auto;
  padding: 6px 8px 10px;
  font-size: 10.5px;
  line-height: 1.45;
  color: #b9c2cc
}

.codeLogItem {
  margin-bottom: 6px
}

.codeLogHead {
  color: #7d8794
}

.codeLogHead b {
  color: #c678dd;
  font-weight: 600
}

.codeLogJson {
  color: #98c379;
  word-break: break-all
}

.clockCtrl {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  display: flex;
  gap: 6px
}

.pauseBtn {
  width: 136px;
  height: 40px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .06);
  color: #f0b429;
  font-size: 17px;
  cursor: pointer;
  display: grid;
  place-items: center;
  padding: 0
}

.pauseBtn.paused {
  background: rgba(240, 180, 41, .2);
  border-color: #f0b429
}

.modeTag {
  font-size: 9px;
  font-weight: 800;
  color: rgba(255, 255, 255, .35);
  letter-spacing: .05em
}

.followLatestBtn {
  border: 1px solid #f0b429;
  font-weight: 800
}

.pitch {
  position: relative;
  flex: 1;
  min-height: 200px;
  overflow: hidden;
  cursor: crosshair;
  touch-action: manipulation
}

.lineHalf {
  position: absolute;
  left: 50%;
  top: 0;
  bottom: 0;
  width: 0;
  border-left: 2px solid rgba(255, 255, 255, .75)
}

.lineCircle {
  position: absolute;
  left: 50%;
  top: 50%;
  height: 27%;
  aspect-ratio: 1;
  transform: translate(-50%, -50%);
  border: 2px solid rgba(255, 255, 255, .78);
  border-radius: 50%
}

.boxL {
  position: absolute;
  left: 0;
  top: 19%;
  bottom: 19%;
  width: 15.5%;
  /* 잔디 띠 경계와 맞춤 — utils/grass.ts PENALTY_BOX_WIDTH */
  border: 2px solid rgba(255, 255, 255, .78);
  border-left: none
}

.arcL {
  position: absolute;
  /* 실제 페널티 아크: 페널티 스폿(11m)을 중심으로 한 반지름 9.15m 원에서
     페널티 박스(16.5m) 밖으로 나온 부분만 보인다. */
  left: calc(15.5% * 2 / 3);
  top: 50%;
  width: 17.19%;
  aspect-ratio: 1;
  transform: translate(-50%, -50%);
  border: 2px solid rgba(255, 255, 255, .78);
  border-radius: 50%;
  clip-path: inset(0 0 0 80%)
}

.boxR {
  position: absolute;
  right: 0;
  top: 19%;
  bottom: 19%;
  width: 15.5%;
  border: 2px solid rgba(255, 255, 255, .78);
  border-right: none
}

.arcR {
  position: absolute;
  right: calc(15.5% * 2 / 3);
  top: 50%;
  width: 17.19%;
  aspect-ratio: 1;
  transform: translate(50%, -50%);
  border: 2px solid rgba(255, 255, 255, .78);
  border-radius: 50%;
  clip-path: inset(0 80% 0 0)
}

.pkSpot {
  position: absolute;
  top: 50%;
  width: 6px;
  height: 6px;
  margin: -3px;
  border-radius: 50%;
  background: rgba(255, 255, 255, .78);
  pointer-events: none
}

/* 골라인에서 11m (경기장 105m 기준) — utils/didLogic.ts PK_SPOT_X 와 같은 값이어야 한다 */
.pkSpotL {
  left: calc(100% * 11 / 105)
}

.pkSpotR {
  right: calc(100% * 11 / 105)
}
.goalNetL,
.goalNetR {
  position: absolute;
  top: 35%;
  bottom: 35%;
  width: 5%;
  background: transparent;
  border: 2px solid rgba(255, 255, 255, .78)
}

.goalNetL {
  left: 0;
  border-left: none
}

.goalNetR {
  right: 0;
  border-right: none
}

.corner {
  position: absolute;
  width: 40px;
  height: 40px;
  border: 2px solid rgba(255, 255, 255, .35);
  border-radius: 50%
}

.cornerTL {
  left: -21px;
  top: -21px
}

.cornerBL {
  left: -21px;
  bottom: -21px
}

.cornerTR {
  right: -21px;
  top: -21px
}

.cornerBR {
  right: -21px;
  bottom: -21px
}

.marker {
  position: absolute;
  width: 14px;
  height: 14px;
  margin: -7px;
  border-radius: 50%;
  background: rgba(235, 235, 235, .72);
  border: 2.5px solid rgba(255, 255, 255, .9);
  box-shadow: 0 0 0 8px rgba(210, 210, 210, .4);
  pointer-events: none
}

.zoneHighlight {
  position: absolute;
  background: rgba(255, 255, 255, .14);
  border: 0;
  pointer-events: none;
  box-sizing: border-box;
  animation: zoneFlash .42s ease-out forwards
}

.editZoneHighlight {
  background: rgba(240, 180, 41, .28);
  border: 2px solid #f0b429;
  animation: none
}

.editMarker {
  background: rgba(240, 180, 41, .85);
  border-color: #fff;
  box-shadow: 0 0 0 8px rgba(240, 180, 41, .3);
  z-index: 2
}

@keyframes zoneFlash {
  0% {
    opacity: 1
  }

  55% {
    opacity: .55
  }

  100% {
    opacity: 0
  }
}



.table.notShown {
  visibility: hidden
}

.tableLoading {
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 24px;
  border: 1px solid rgba(255, 255, 255, .14);
  border-radius: 0 0 10px 10px;
  background: #1f2329;
  height: 198px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-top: 1px solid rgba(255, 255, 255, .08);
  color: rgba(255, 255, 255, .55);
  font-size: 14px;
  font-weight: 600
}

.tableLoading.expanded {
  height: 356px
}

/* 기록실 아래 24px는 비워 둔다. 드래그하던 손가락이 화면 아래 가장자리에 닿아
   안드로이드 내비게이션 바가 올라오는 일을 줄이기 위함.
   높이 198px = 헤더 + 기록 4행(42px). 스코어바를 줄인 만큼 늘려서 경기장 크기는 그대로. */
.table {
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 24px;
  border: 1px solid rgba(255, 255, 255, .14);
  border-radius: 0 0 10px 10px;
  background: #1f2329;
  height: 198px;
  box-sizing: border-box;
  padding-bottom: 0;
  overflow-y: auto;
  border-top: 1px solid rgba(255, 255, 255, .08);
  transition: height .18s ease
}

.table.expanded {
  height: 356px
}

.thead,
.trow {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 4px;
  padding: 8px 10px
}

.thead span,
.trow span {
  min-width: 0;
  text-align: center;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap
}

.thead span:last-child,
.trow span:last-child {
  text-align: left;
  padding-left: 18px
}

/* 선수 버튼 칸은 왼쪽 여백을 줄여, 긴 이름의 버튼이 오른쪽에서 잘리지 않게 한다. */
.trow span:last-child {
  padding-left: 4px
}

.thead {
  background: #f0b429;
  color: #1a1a1a;
  font-weight: 800;
  font-size: 12px;
  padding-top: 4px;
  padding-bottom: 4px;
  position: sticky;
  top: 0;
  /* No 칸(.noCell)이 position:relative 라, z-index 가 없으면 스크롤된 행 번호가 헤더 위로 비친다 */
  z-index: 2
}

.trow {
  color: #ddd;
  padding: 4px 10px;
  font-size: 19px;
  font-weight: 500;
  min-height: 42px;
  align-items: center;
  border-bottom: 1px solid rgba(255, 255, 255, .14);
  cursor: pointer;
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none;
  touch-action: manipulation
}

/* 지금 입력 중인 가안 행 — 경기 중 한눈에 찾도록 청록 배경 + 왼쪽 띠로 진하게 표시 */
.trow.draft {
  color: rgba(255, 255, 255, .9);
  font-style: italic;
  font-weight: 700;
  cursor: default;
  background: rgba(45, 212, 191, .26);
  box-shadow: inset 4px 0 #2dd4bf
}

/* 방금 입력한 기록 행 — 가안 행과 같은 청록색으로 이어서 표시 */
.trow.justEntered {
  color: #fff;
  font-weight: 700;
  background: rgba(45, 212, 191, .26);
  box-shadow: inset 4px 0 #2dd4bf
}

.trow.editing {
  background: rgba(240, 180, 41, .1)
}

/* 짧게 눌러 선택한 행 — 청록 배경 + 얇은 왼쪽 띠로 은은하게 구분 */
.trow.peeking {
  background: rgba(45, 212, 191, .14);
  box-shadow: inset 3px 0 rgba(45, 212, 191, .8)
}

/* 기록표 Act 칸의 PK 표시 — R(PK) */
.pkTag {
  margin-left: 3px;
  color: #c4c8ce;
  font-size: 11px;
  font-weight: 700
}

/* 슈팅 기록 드롭다운으로 이동한 행 — 잠깐 청록색으로 표시 */
.trow.jumped {
  background: rgba(45, 212, 191, .24);
  box-shadow: inset 3px 0 #2dd4bf
}

/* 태블릿(터치) 전용 — hover 가 없으니 가만히 있을 때부터 "누를 수 있는 칸"으로 보여야 하고,
   손가락으로 정확히 누를 수 있게 행(42px) 안에서 최대한 크게 잡는다.
   아직 선수를 안 고른 칸은 옅게 채운 노랑 + 점선으로 "비어 있는 자리"를 표현한다. */
.playerBtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  min-width: 88px;
  padding: 0 14px;
  white-space: nowrap;
  border-radius: 8px;
  border: 1.5px solid #f0b429;
  background: #f0b429;
  color: #1a1a1a;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: .02em;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
  transition: transform .08s, background .08s
}

/* 누르는 순간의 피드백 — 터치에선 이게 유일한 반응이라 확실하게 준다. */
.playerBtn:active {
  transform: scale(.95);
  border-color: #c99212;
  background: #c99212
}

/* 배정된 선수는 "해야 할 일"(점선 노랑)이 아니라 이미 채워진 값이므로,
   어두운 표에 녹아드는 차분한 칩으로 보여준다. */
.playerBtn.assigned {
  border: 1.5px solid rgba(255, 255, 255, .16);
  background: rgba(255, 255, 255, .07);
  color: #e8eaed;
  letter-spacing: .01em
}

/* 눌렀을 때도 노랑으로 바꾸지 않고, 같은 톤에서 살짝 밝아지기만 한다. */
.playerBtn.assigned:active {
  border-color: rgba(255, 255, 255, .28);
  background: rgba(255, 255, 255, .16);
  color: #e8eaed
}

.editTimeRow {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  align-items: center;
  gap: 4px;
  padding: 2px 0;
  min-width: 0
}

.editInfoRow {
  display: contents
}

.editClock {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 10px;
  padding-left: 28px;
  min-width: 0;
  overflow: visible
}

.editUnit {
  display: flex;
  align-items: center;
  gap: 5px
}

.editUnit b {
  min-width: 30px;
  text-align: center;
  color: #f0b429;
  font-family: monospace;
  font-size: 16px;
  font-weight: 900
}

.editColon {
  margin: 0 8px;
  color: #f0b429;
  font-weight: 900;
  font-size: 18px
}

.editStep {
  width: 38px;
  height: 24px;
  border-radius: 4px;
  border: 1px solid rgba(240, 180, 41, .7);
  background: rgba(240, 180, 41, .14);
  color: #f0b429;
  font-size: 17px;
  font-weight: 900;
  cursor: pointer;
  display: grid;
  place-items: center;
  padding: 0;
  line-height: 1
}

.editStep:hover {
  background: rgba(240, 180, 41, .25)
}

.editApplyInline,
.editDeleteInline,
.editCancelInline {
  height: 24px;
  padding: 0 12px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 800;
  cursor: pointer;
  flex-shrink: 0
}

.editApplyInline {
  margin-left: 28px
}

.editDeleteInline,
.editCancelInline {
  margin-left: 10px
}

.editTimeVal {
  font-family: monospace;
  font-size: 13px;
  font-weight: 800;
  color: #f0b429;
  min-width: 58px;
  text-align: center
}

/* 선수선택 화면 (액트 입력창 자리에서 전환) */
.pickGroup {
  display: flex;
  flex-direction: column;
  gap: 12px;
  animation: pickGroupSlideIn .28s cubic-bezier(.22, .8, .3, 1) both
}

@keyframes pickGroupSlideIn {
  from {
    opacity: 0;
    transform: translateX(100%)
  }

  to {
    opacity: 1;
    transform: translateX(0)
  }
}

.pickField {
  position: relative;
  flex: 1;
  min-height: 0;
  /* 줄 간격이 유니폼 카드보다 넓게 남는 높이까지만 — 남는 공간은 버튼 아래로 보내 버튼을 위로 올린다 */
  max-height: 560px;
  border: 1px solid rgba(255, 255, 255, .1);
  background: rgba(255, 255, 255, .02)
}

.pickOutfield {
  position: absolute;
  inset: 0 0 116px
}

.pickGoalkeeperRow {
  position: absolute;
  inset: auto 0 0;
  height: 116px;
  display: grid;
  grid-template-columns: 1fr 1.4fr 1fr;
  align-items: center;
  border-top: 1px solid rgba(255, 255, 255, .18)
}

.pickField .pickTarget,
.pickField .goalkeeperTarget {
  transform: none;
  min-width: 0;
  padding: 6px;
  justify-content: center;
  border-radius: 0;
  border-color: rgba(255, 255, 255, .14);
  touch-action: manipulation
}

.pickField .goalkeeperTarget {
  position: relative;
  height: 100%;
  width: 100%
}

.pickField .jname {
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: 14px;
  font-weight: 700
}

.jersey {
  position: absolute;
  transform: translate(-50%, -50%);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  min-width: 96px;
  padding: 14px 18px;
  border: 1px solid transparent;
  border-radius: 4px;
  background: transparent;
  cursor: pointer
}

.jersey:hover {
  border-color: rgba(240, 180, 41, .5);
  background: rgba(240, 180, 41, .08)
}

.jersey.on {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .2)
}

/* 기록 시각 전에 교체로 나간 선수 — 보이되 고를 수 없다 */
.jersey:disabled {
  opacity: .3;
  filter: grayscale(1);
  cursor: default;
  pointer-events: none
}

.shirt {
  width: 34px;
  height: 30px;
  display: grid;
  place-items: center;
  color: #1a1a1a;
  font-weight: 900;
  font-size: 13px;
  background: #c9ccd1;
  clip-path: polygon(0 22%, 22% 0, 35% 8%, 65% 8%, 78% 0, 100% 22%, 84% 38%, 84% 100%, 16% 100%, 16% 38%)
}

.jersey.on .shirt {
  background: #f0b429
}

.jname {
  color: #ddd;
  font-size: 12px;
  white-space: nowrap
}

/* 골키퍼 라인 양 끝: 왼쪽 Reset, 오른쪽 터치 닫기 토글 */
.pickLineBtn {
  position: relative;
  transform: none;
  margin: 0 10px;
  min-height: 48px;
  z-index: 1;
  min-width: 72px;
  padding: 8px 10px;
  border-radius: 4px;
  font-weight: 800;
  font-size: 12px;
  line-height: 1.2;
  cursor: pointer;
  border: 1px solid rgba(255, 255, 255, .25);
  background: transparent;
  color: rgba(255, 255, 255, .6)
}

.pickReset {
  border-color: #e5484d;
  color: #e5484d
}

.pickReset:hover {
  background: rgba(229, 72, 77, .15)
}

.pickSubmitToggle.on {
  border-color: #f0b429;
  background: #f0b429;
  color: #191919
}

/* Submit ON/OFF 아래에 교체 IN/OUT 보기 토글을 세로로 쌓는다 */
.pickLineTools {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0 10px
}

.pickLineTools .pickLineBtn {
  margin: 0
}

.pickSwapToggle {
  white-space: nowrap
}

.pickSwapToggle .swapSub {
  display: inline-block;
  font-size: 10px
}

.pickSwapToggle.on {
  border-color: #4cc38a;
  background: #4cc38a;
  color: #191919
}

.shirtTag.outTag {
  color: #e5484d;
  border-color: rgba(229, 72, 77, .6)
}

.pickSubs {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: 4px 6px;
  border: 1px solid rgba(255, 255, 255, .1);
  background: rgba(255, 255, 255, .02)
}

.pickSubsLabel {
  color: rgba(255, 255, 255, .45);
  font-size: 11px;
  font-weight: 800;
  line-height: 1.2;
  text-align: center;
  margin-right: 6px
}

/* 자책골(OWN) — 교체 OUT 줄 오른쪽 끝. 태블릿 터치 기준: hover 없이 :active 로 눌림 표시 */
.pickOwnBtn {
  margin-left: auto;
  min-width: 64px;
  min-height: 48px;
  display: grid;
  place-items: center;
  align-content: center;
  gap: 1px;
  padding: 4px 10px;
  border: 1px solid #e5484d;
  border-radius: 4px;
  background: transparent;
  color: #e5484d;
  font-size: 15px;
  font-weight: 900;
  cursor: pointer
}

.pickOwnBtn span {
  font-size: 10px;
  font-weight: 700
}

.pickOwnBtn:active {
  background: rgba(229, 72, 77, .2)
}

.pickOwnBtn.on {
  border-color: #f0b429;
  background: #f0b429;
  color: #191919
}

/* 선수 선택창 표시 — 유니폼(.shirt) 바로 옆에 붙인다: In 은 왼쪽 위, 카드(경고/퇴장)는 오른쪽 위.
   .shirt 는 clip-path 로 잘리므로 감싸는 .shirtWrap 을 기준으로 배치한다. */
.shirtWrap {
  position: relative;
  display: grid
}

.shirtTag {
  position: absolute;
  top: -5px;
  right: calc(100% + 3px);
  font-size: 9px;
  line-height: 1.4;
  color: rgba(255, 255, 255, .5);
  border: 1px solid rgba(255, 255, 255, .2);
  border-radius: 3px;
  padding: 0 3px;
  pointer-events: none
}

.jersey .cardMark {
  position: absolute;
  top: -5px;
  left: calc(100% + 3px);
  width: 8px;
  height: 11px;
  border-radius: 1px;
  pointer-events: none
}

.jersey .cardMark.y {
  background: #f5c518
}

.jersey .cardMark.r {
  background: #e5484d
}

.jersey.subJersey {
  position: static;
  transform: none;
  min-width: 84px;
  padding: 10px 14px
}

/* The entire formation cell is selectable; shirts stay centered within it. */
.pickField .shirt {
  width: 50px;
  height: 44px;
  font-size: 18px
}

.pickActions {
  flex: 0 0 auto;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  padding: 0 6px 4px
}

.pickCancel,
.pickSubmit {
  height: 48px;
  border-radius: 4px;
  font-weight: 800;
  font-size: 13px;
  cursor: pointer;
  border: 1px solid #f0b429;
  background: transparent;
  color: #f0b429
}

.pickSubmit {
  border-color: rgba(255, 255, 255, .2);
  color: rgba(255, 255, 255, .5)
}

.pickSubmit:not(:disabled) {
  border-color: #f0b429;
  background: #f0b429;
  color: #191919
}

.pickSubmit:disabled {
  cursor: not-allowed
}

.pickCancel:hover {
  background: rgba(240, 180, 41, .15)
}

.finishControls {
  position: absolute;
  top: 8px;
  right: 8px;
  display: flex;
  align-items: center;
  gap: 6px;
  z-index: 4
}

.inputTriggerControl {
  display: flex;
  gap: 2px;
  padding: 3px;
  margin-right: 4px;
  border: 1px solid #42535c;
  border-radius: 6px;
  background: #111a20
}

.inputTriggerControl button {
  min-height: 30px;
  padding: 4px 8px;
  border: 1px solid transparent;
  border-radius: 3px;
  background: transparent;
  color: #a8b5bd;
  font-size: 11px;
  font-weight: 700;
  white-space: nowrap;
  cursor: pointer;
  touch-action: manipulation
}

.inputTriggerControl button.selected {
  border-color: #5eead4;
  background: #14534d;
  color: #ccfbf1
}

.finishBtn,
.lobbyExitBtn {
  height: 40px;
  padding: 0 12px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .16);
  background: rgba(255, 255, 255, .06);
  color: #ddd;
  font-weight: 700;
  font-size: 13px;
  cursor: pointer
}

.lobbyExitBtn {
  color: rgba(255, 255, 255, .72);
  background: rgba(255, 255, 255, .035)
}

/* 최종 RAW 수정 화면: 퇴장하기(회색)와 구분되게 수정 완료는 옅은 금색 톤을 입힌다. */
.finishBtn.finalCorrectionDone {
  border-color: rgba(240, 180, 41, .45);
  background: rgba(240, 180, 41, .1);
  color: #f3c75a
}

.finishBtn.finalCorrectionDone:active:not(:disabled) {
  background: rgba(240, 180, 41, .2)
}

.finishBtn.isBusy {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  cursor: progress;
  opacity: 1;
  border-color: #f0b429;
  color: #f0b429
}

.btnSpinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(240, 180, 41, .3);
  border-top-color: #f0b429;
  border-radius: 50%;
  animation: btnSpin .7s linear infinite
}

@keyframes btnSpin {
  to {
    transform: rotate(360deg)
  }
}

.titleRow {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 40px;
  padding-right: 210px;
  min-width: 0
}

.headerSaveStatus {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
  max-width: 170px;
  z-index: 5;
}

.headerSaveStatus :deep(.liveRoomStatus.compact) {
  display: flex;
  flex-wrap: nowrap;
  padding: 4px 0;
  max-height: none;
}

.headerSaveStatus :deep(.compact span) { flex: 1; }
.headerSaveStatus :deep(.liveRoomStatus > button),
.headerSaveStatus :deep(.conflictDetails) {
  position: absolute;
  top: 100%;
  left: 0;
  width: max-content;
  max-width: 300px;
  padding: 6px;
  background: #17212d;
  z-index: 6;
}
.headerSaveStatus :deep(.conflictDetails) { top: calc(100% + 32px); }


.sizeUpToggle {
  height: 34px;
  padding: 0 10px;
  border: 1px solid rgba(255, 255, 255, .22);
  border-radius: 4px;
  background: rgba(255, 255, 255, .06);
  color: #ddd;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: .03em;
  cursor: pointer;
}
.sizeUpToggle.on {
  border-color: #f0b429;
  color: #f0b429;
  background: rgba(240, 180, 41, .16);
}
.goalContainer { display: contents; }
section.right.sizeUp > .kickGroup,
section.right.sizeUp > .shootingGroup {
  min-height: 0;
  display: flex;
  flex-direction: column;
  border-color: rgba(255, 255, 255, .8);
}
section.right.sizeUp > .kickGroup { flex: 1 1 0; }
section.right.sizeUp > .shootingGroup { flex: 0 0 auto; }
section.right.sizeUp .kickGrid {
  flex: 1;
  min-height: 0;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  grid-template-rows: 220px minmax(0, 1fr) 6px minmax(0, 1fr);
}
section.right.sizeUp .kickGrid::after {
  content: '';
  grid-column: 1 / -1;
  grid-row: 3;
  align-self: center;
  height: 1px;
  background: rgba(255, 255, 255, .8);
  pointer-events: none;
}
section.right.sizeUp .kickPrimary { height: 100%; }
section.right.sizeUp .kickResult { height: 100%; }
section.right.sizeUp .kick-p { grid-column: 1; grid-row: 1; }
section.right.sizeUp .kick-c { grid-column: 2; grid-row: 1; }
section.right.sizeUp .kick-b { grid-column: 1; grid-row: 2; }
section.right.sizeUp .kick-x { grid-column: 2; grid-row: 2; }
section.right.sizeUp .stacked { display: contents; }
section.right.sizeUp .stacked .actBtn:first-child { grid-column: 1; grid-row: 4; }
section.right.sizeUp .stacked .actBtn:last-child { grid-column: 2; grid-row: 4; }
section.right.sizeUp .shootingGroup { position: relative; }
section.right.sizeUp .shootingGroup .groupTitle { order: 0; }
section.right.sizeUp .liveRoomGap { order: 1; }
/* The whole shooting panel, including its 38px header, aligns with the table. */
section.right.sizeUp .shootGrid { order: 2; flex: 0 0 146px; min-height: 0; margin-bottom: 0; }
section.right.sizeUp .shootGrid .actBtn { height: 100%; }
section.right.sizeUp .goalContainer.goalOverlay {
  position: absolute;
  z-index: 3;
  inset: auto 7px 7px;
  height: auto;
  display: flex;
  flex-direction: column;
  padding: 8px;
  background: #1e222a;
  border: 1px solid rgba(255, 255, 255, .22);
  box-shadow: 0 4px 16px rgba(0, 0, 0, .45);
}
section.right.sizeUp .goalOverlay .goal {
  flex: 0 0 auto;
  width: 100%;
  aspect-ratio: 628 / 300;
}
section.right.sizeUp .goalContainer.hiddenGoal { display: none; }
.closeGoalOverlay {
  position: absolute;
  z-index: 5;
  top: 2px;
  right: 3px;
  width: 28px;
  height: 28px;
  color: #ddd;
  background: #30353c;
  border: 1px solid rgba(255, 255, 255, .3);
  border-radius: 4px;
  cursor: pointer;
}
.mirrorWrap {
  position: relative
}

.mirrorIcon {
  width: 34px;
  height: 34px;
  display: grid;
  place-items: center;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .06);
  color: #ddd;
  font-size: 13px;
  padding: 0;
  cursor: pointer
}

.mirrorIcon.locked,
.sizeUpToggle.locked {
  opacity: .35;
  pointer-events: none
}

.mirrorIcon.on {
  border-color: #f0b429;
  color: #f0b429;
  background: rgba(240, 180, 41, .18)
}

.mirrorPop {
  position: absolute;
  z-index: 30;
  top: 38px;
  left: 0;
  width: 200px;
  padding: 10px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, .16);
  background: #1b1e22;
  box-shadow: 0 14px 40px rgba(0, 0, 0, .6);
  display: flex;
  flex-direction: column;
  gap: 9px
}

.mirrorPop .popOpts {
  grid-template-columns: repeat(2, 1fr)
}

.finishBtn:hover,
.lobbyExitBtn:hover {
  background: rgba(255, 255, 255, .14);
  border-color: rgba(255, 255, 255, .3)
}

/* 수정 완료는 마우스를 올려도 금색 톤을 유지한다(위 회색 hover 가 덮지 않게). */
.finishBtn.finalCorrectionDone:hover {
  background: rgba(240, 180, 41, .18);
  border-color: rgba(240, 180, 41, .6)
}

/* 전반 종료 버튼과 같은 자리(절대위치)를 그대로 쓴다 — 레이아웃이 밀리면 안 된다 */
.editActions {
  position: absolute;
  top: 8px;
  left: 10px;
  right: 10px;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
  z-index: 4
}

.right.editing {
  padding-top: 10px
}

.editTitle {
  visibility: hidden
}

.editActions button {
  height: 40px;
  width: 100%;
  padding: 0 10px;
  border-radius: 5px;
  font-weight: 800;
  font-size: 14.5px;
  letter-spacing: .02em;
  cursor: pointer;
  border: 1px solid transparent
}

.editApply {
  background: #f0b429;
  border-color: #f0b429;
  color: #191919
}

.editApply:hover {
  background: #ffc84a
}

.editApply:disabled {
  opacity: .4;
  cursor: default;
  pointer-events: none
}

.editDelete {
  background: rgba(217, 90, 90, .15);
  border-color: rgba(217, 90, 90, .5);
  color: #e07a7a
}

.editDelete:hover {
  background: rgba(217, 90, 90, .28)
}

.editCancel {
  background: rgba(255, 255, 255, .06);
  border-color: rgba(255, 255, 255, .16);
  color: #ddd
}

.editCancel:hover {
  background: rgba(255, 255, 255, .14)
}

section.right {
  position: relative;
  width: 567.3359px;
  min-width: 567.3359px;
  min-height: 0;
  background: #1e2126;
  display: flex;
  flex-direction: column;
  padding: 10px;
  /* 아래쪽은 기록실(bottom: 24px)과 끝선을 맞춘다: 16 + 슈팅 그룹 테두리 1 + 안쪽 여백 7 = 24px */
  padding-bottom: 16px;
  gap: 10px;
  overflow: hidden
}

section.right h1 {
  margin: 0;
  text-align: left;
  display: flex;
  align-items: center;
  min-height: 40px;
  color: #fff;
  font-size: 18px
}

.group {
  border: 1px solid rgba(255, 255, 255, .1);
  padding: 7px;
  background: rgba(255, 255, 255, .02)
}

.group:last-of-type {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column
}

.groupTitle {
  color: #eee;
  font-weight: 800;
  margin-bottom: 8px;
  /* 오른쪽 아래 여백(16px)을 늘린 만큼 제목 두 줄을 줄여서 골대 크기를 유지한다 */
  font-size: 16px;
  line-height: 1.2
}

.kickGrid {
  display: grid;
  grid-template-columns: repeat(80, minmax(0, 1fr));
  grid-template-rows: 120px 72px;
  gap: 5px
}

.stacked {
  grid-column: 59/81;
  grid-row: 1;
  min-width: 0;
  display: grid;
  grid-template-rows: 1fr 1fr;
  gap: 3px
}

.actBtn {
  min-width: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  height: 84px;
  border-radius: 0;
  border: 1px solid rgba(255, 255, 255, .18);
  background: linear-gradient(135deg, rgba(255, 255, 255, .075), rgba(255, 255, 255, .035));
  color: rgba(255, 255, 255, .45);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .06), inset 0 -2px 0 rgba(0, 0, 0, .18);
  cursor: pointer;
  touch-action: none;
  -webkit-tap-highlight-color: transparent;
  user-select: none;
  -webkit-user-select: none
}

.actBtn.small {
  height: auto;
  min-height: 0;
  flex-direction: row;
  justify-content: center;
  padding: 0 4px;
  gap: 8px
}

.actBtn.small b {
  padding-right: 8px;
  border-right: 1px solid rgba(255, 255, 255, .22)
}

.kickPrimary {
  height: 120px
}

.kick-c {
  grid-column: 1/30;
  grid-row: 1
}

.kick-p {
  grid-column: 30/59;
  grid-row: 1
}

.kickResult {
  height: 72px;
  flex-direction: row;
  gap: 16px
}

.kick-x {
  grid-column: 1/41;
  grid-row: 2
}

.kick-b {
  grid-column: 41/81;
  grid-row: 2
}

.kickResult .divider {
  color: rgba(255, 255, 255, .2);
  font-size: 24px
}

.actBtn b {
  font-size: 29px
}

.actBtn span {
  font-size: 14px;
  font-weight: 700
}

.stacked .actBtn span {
  font-size: 12px
}

.kickPrimary,
.shootGrid .actBtn {
  flex-direction: row;
  gap: 12px
}

.kickPrimary b,
.shootGrid .actBtn b {
  padding-right: 12px;
  border-right: 1px solid rgba(255, 255, 255, .22)
}

.actBtn:disabled {
  opacity: .35;
  border-color: rgba(255, 255, 255, .15);
  color: rgba(255, 255, 255, .4);
  cursor: not-allowed
}

@media (hover: hover) {
  .actBtn:not(:disabled):hover {
    background: rgba(255, 255, 255, .1);
    border-color: rgba(255, 255, 255, .32)
  }
}

.actBtn:not(:disabled):active {
  box-shadow: inset 0 2px 4px rgba(0, 0, 0, .3)
}

/* 방금 터치로 입력한 버튼 — 다음 입력 전까지 hover 처럼 표시해 둔다.
   available/on 규칙보다 앞에 둬서, 다음 위치를 찍으면 그 상태가 우선 보이게 한다. */
.actBtn.recent:not(:disabled) {
  background: linear-gradient(135deg, #f0b429, #d79e20);
  border-color: #f0b429;
  color: #191919;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .25), inset 0 -2px 0 rgba(120, 75, 0, .28), 0 2px 5px rgba(0, 0, 0, .2)
}

/* X/B 는 노란색이 아닌 흰색으로 표시한다. */
.actBtn.kickResult.recent:not(:disabled) {
  background: linear-gradient(135deg, #f4f4f4, #d9d9d9);
  border-color: #ffffff;
  color: #161616;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .5), inset 0 -2px 0 rgba(0, 0, 0, .18), 0 2px 5px rgba(0, 0, 0, .2)
}

.actBtn.kickResult.recent .divider {
  color: rgba(0, 0, 0, .25)
}

/* 3단계: 기본(회색) → 위치를 찍으면 available(테두리+텍스트만 노란색) → 실제 사용한 것만 on(안까지 채움).
   X/B(결과)는 이 셋 중 어느 클래스도 받지 않으므로 항상 기본 회색 그대로다. */
.actBtn.available:not(:disabled) {
  border-color: #f0b429;
  background: linear-gradient(135deg, rgba(240, 180, 41, .14), rgba(240, 180, 41, .06));
  color: #f0b429;
  box-shadow: inset 0 1px 0 rgba(240, 180, 41, .18), inset 0 -2px 0 rgba(0, 0, 0, .16)
}

@media (hover: hover) {
  .actBtn.available:not(:disabled):hover {
    background: rgba(240, 180, 41, .2)
  }
}

.actBtn.on:not(:disabled) {
  background: linear-gradient(135deg, #f0b429, #d79e20);
  border-color: #f0b429;
  color: #191919;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .25), inset 0 -2px 0 rgba(120, 75, 0, .28), 0 2px 5px rgba(0, 0, 0, .2)
}

@media (hover: hover) {
  .actBtn.on:not(:disabled):hover {
    background: #ffc84a
  }
}

/* X/B 는 절대 노란색이 되지 않는다 — 결과로 선택된 상태는 회색 계열로 채운다 (specificity 로 위 규칙을 덮는다) */
.actBtn.kickResult.on:not(:disabled) {
  background: linear-gradient(135deg, #f4f4f4, #d9d9d9);
  border-color: #ffffff;
  color: #161616;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .5), inset 0 -2px 0 rgba(0, 0, 0, .18), 0 2px 5px rgba(0, 0, 0, .2)
}

.actBtn.kickResult.on .divider {
  color: rgba(0, 0, 0, .25)
}

@media (hover: hover) {
  .actBtn.kickResult.on:not(:disabled):hover {
    background: #ffffff
  }
}

/* 입력 방식과 무관하게 누르는 동안 깊게 들어간 키 모양을 유지한다. */
.actBtn.actBtn.pressing:not(:disabled) {
  transform: translateY(3px) scale(.95);
  background: linear-gradient(180deg, #805414, #b77d20);
  border-color: #f0b429;
  color: #fff;
  box-shadow: inset 0 5px 10px rgba(0, 0, 0, .65), inset 0 -1px 0 rgba(255, 255, 255, .15);
  text-shadow: 0 1px 2px rgba(0, 0, 0, .4)
}

.actBtn.pressing .divider {
  color: rgba(255, 255, 255, .35)
}

.shootGrid {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr;
  gap: 8px;
  margin-bottom: 12px
}

.goal {
  position: relative;
  flex: 1 1 240px;
  min-height: 0;
  margin-top: 0;
  opacity: .5;
  pointer-events: none;
  transition: opacity .08s, transform .08s;
  transform: scale(.985);
  cursor: crosshair;
  background: linear-gradient(180deg, rgba(255, 255, 255, .018), transparent 40%)
}

/* Occupy the original 54px gap without moving the buttons or goal. */
.liveRoomGap {
  flex: 0 0 38px;
  height: 38px;
  min-width: 0;
  display: flex;
  align-items: center;
  overflow: hidden;
}

.editTools {
  display: flex;
  gap: 8px;
  margin-left: auto;
  flex: 0 0 auto
}

/* 수정 화면에서는 슈팅 기록 목록이 골대 위로 펼쳐지도록 잘라내지 않는다 */
.liveRoomGap.menuOpen {
  overflow: visible;
  position: relative;
  z-index: 30
}

.shootJump {
  position: relative;
  flex: 0 0 auto;
  margin-right: 8px
}

.shootJumpBtn {
  display: inline-flex;
  align-items: center;
  gap: 6px
}

.shootJumpBtn:disabled {
  opacity: .4;
  cursor: default
}

.shootJumpBtn .caret {
  font-style: normal;
  font-size: 10px;
  transition: transform .15s
}

.shootJumpBtn.on .caret {
  transform: rotate(180deg)
}

.shootMenu {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  width: 240px;
  max-height: 300px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid rgba(240, 180, 41, .45);
  border-radius: 6px;
  background: #1a1d22;
  box-shadow: 0 10px 28px rgba(0, 0, 0, .55);
  display: flex;
  flex-direction: column;
  gap: 2px
}

.shootItem {
  display: grid;
  grid-template-columns: 20px 1fr 28px 52px;
  align-items: center;
  gap: 8px;
  flex: 0 0 40px;
  height: 40px;
  padding: 0 10px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: #e6e6e6;
  font-size: 14px;
  text-align: left;
  cursor: pointer
}

.shootItem:active {
  background: rgba(240, 180, 41, .18)
}

.errorTimeItem {
  grid-template-columns: 1fr auto;
}

.errorTimeNos {
  color: #aeb6c0;
  font-size: 12px;
  white-space: nowrap;
}

.shootTime {
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap
}

.shootNo {
  color: #7d838c;
  font-size: 12px;
  font-weight: 700;
  font-variant-numeric: tabular-nums
}

.shootDtp {
  margin-left: 4px;
  color: #c4c8ce;
  font-size: 10px;
  font-weight: 700
}

.shootAct {
  justify-self: center;
  width: 24px;
  height: 22px;
  line-height: 22px;
  border-radius: 4px;
  background: rgba(255, 255, 255, .08);
  color: #cfd3da;
  font-size: 12px;
  font-weight: 800;
  text-align: center
}

.shootAct.pk {
  width: 28px;
  font-size: 11px
}

.shootRes {
  justify-self: end;
  color: #9aa0a8;
  font-size: 12px;
  font-weight: 700
}

.shootItem.isGoal .shootTime {
  color: #f0b429
}

.shootItem.isGoal .shootRes {
  color: #111;
  background: #f0b429;
  padding: 2px 6px;
  border-radius: 3px
}

.goal.active {
  opacity: 1;
  pointer-events: auto;
  transform: scale(1)
}

.goalFrame {
  position: absolute;
  left: 15%;
  right: 15%;
  top: 42%;
  bottom: 0;
  width: auto;
  height: auto;
  margin: 0;
  border: 10px solid #e8e8e8;
  border-bottom: none;
  border-radius: 2px 2px 0 0;
  cursor: crosshair;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
  background:
    linear-gradient(180deg, rgba(86, 110, 105, .16), transparent 16%),
    repeating-linear-gradient(0deg, rgba(122, 160, 151, .10) 0 1px, transparent 1px 18px),
    repeating-linear-gradient(90deg, rgba(122, 160, 151, .07) 0 1px, transparent 1px 22px),
    linear-gradient(180deg, #27302d, #151b1b 62%, #101414);
  box-shadow: inset 0 18px 26px rgba(0, 0, 0, .35), inset 0 -22px 30px rgba(0, 0, 0, .5), 0 4px 10px rgba(0, 0, 0, .5), 0 0 0 2px rgba(190, 205, 201, .12);
}

/* 포스트·크로스바 바깥 1m DSP 기준선: 골문과 이 U자 선 사이 띠가 클릭 가능한 DSP 범위다. */
/* 1m 경계선 위치(18.23%/5.44%)는 스크립트의 GUIDE_TOP/GUIDE_SIDE(실측 규격 기준 계산값)와
   반드시 같이 맞춰야 한다 — 프레임 크기(70%×58%)를 7.32m×2.44m 기준으로 1m 환산한 값이다. */
.hxDivider {
  position: absolute;
  left: 0;
  right: 0;
  top: 18.23%;
  border-top: 2px solid rgba(225, 229, 232, .7);
  box-shadow: 0 1px 0 rgba(0, 0, 0, .3);
  pointer-events: none;
  z-index: 3
}

.meterGuide {
  position: absolute;
  left: 5.44%;
  right: 5.44%;
  top: 18.23%;
  bottom: 0;
  border: 2px solid rgba(225, 229, 232, .7);
  border-bottom: 0;
  box-shadow: 0 0 0 1px rgba(0, 0, 0, .3);
  pointer-events: none;
  z-index: 3
}

.goalZone {
  cursor: pointer;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
  user-select: none;
  -webkit-user-select: none;
  color: #f0b429;
  font-weight: 800;
  font-size: 11px;
  display: grid;
  place-items: center
}

.goalMissButton {
  padding: 0;
  border: 1px solid rgba(255, 255, 255, .24);
  background: rgba(35, 38, 43, .92);
  color: rgba(255, 255, 255, .72)
}

@media (hover: hover) {
  .goalMissButton:hover {
    border-color: #f0b429;
    background: rgba(240, 180, 41, .2);
    color: #f0b429
  }
}

/* 좌표 없는 바깥 결과 버튼은 각 실측 가이드라인 바깥 영역을 정확히 채운다. */
.hx {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 18.23%;
  font-size: 10px;
  letter-spacing: .08em
}

.lx {
  position: absolute;
  left: 0;
  top: 18.23%;
  bottom: 0;
  width: 5.44%
}

.rx {
  position: absolute;
  right: 0;
  top: 18.23%;
  bottom: 0;
  width: 5.44%
}

/* H/L/R — 위치를 저장하는 포스트·크로스바 바깥 1m 이내(근접 미스) 영역. */
.h {
  position: absolute;
  left: 5.44%;
  right: 5.44%;
  top: 18.23%;
  height: 23.77%;
  text-align: center;
  color: rgba(255, 255, 255, .6);
  font-size: 10px;
  letter-spacing: .08em
}

.l {
  position: absolute;
  left: 5.44%;
  top: 42%;
  bottom: 0;
  width: 9.56%;
  color: rgba(255, 255, 255, .68)
}

.r {
  position: absolute;
  right: 5.44%;
  top: 42%;
  bottom: 0;
  width: 9.56%;
  color: rgba(255, 255, 255, .68)
}

.goalCenter {
  position: absolute;
  inset: 0;
  color: transparent;
  font-size: 0;
  pointer-events: none
}

@media (hover: hover) {
  .goalAimZone:hover {
    background: rgba(240, 180, 41, .08)
  }
}

.goalResultButtons {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr;
  gap: 8px;
  margin-top: 8px;
  /* 골대(.goal)와 같이, 슛 액트를 눌러 결과를 기다릴 때만 활성화한다. */
  opacity: .5;
  pointer-events: none;
  transition: opacity .08s
}

.goalResultButtons.active {
  opacity: 1;
  pointer-events: auto
}

.goalResultBtn {
  height: 40px;
  border: 1px solid rgba(255, 255, 255, .38);
  background: #292d31;
  color: #f1f1f1;
  font-weight: 900;
  font-size: 15px;
  cursor: pointer;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
  user-select: none;
  -webkit-user-select: none
}

/* 터치에선 hover 가 없으니 누르는 순간의 피드백을 확실히 준다. */
.goalResultBtn:active,
.goalMissButton:active {
  background: rgba(240, 180, 41, .3)
}

@media (hover: hover) {
  .goalResultBtn:hover {
    background: #353a3f
  }
}

.goalResultBtn.resGoal {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .16);
  color: #f0b429
}

@media (hover: hover) {
  .goalResultBtn.resGoal:hover {
    background: rgba(240, 180, 41, .3)
  }
}

/* ---- 선수 교체 --------------------------------------------------------------
   선수선택(pickGroup)과 같은 자리 — 액트 입력창 영역 안에서만 화면을 바꾼다.
   왼쪽 경기장·기록표는 계속 보여야 하므로 절대 덮지 않는다. */
.swapIcon.on {
  border-color: rgba(240, 180, 41, .7);
  background: rgba(240, 180, 41, .18);
  color: #f0b429
}

.swapIcon .swapGlyph {
  display: block
}

.subGroup {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1;
  min-height: 0;
  animation: pickGroupSlideIn .28s cubic-bezier(.22, .8, .3, 1) both
}

.subCols {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px
}

.subSection {
  min-width: 0
}

.subSection+.subSection {
  border-left: 1px solid rgba(255, 255, 255, .45);
  padding-left: 12px
}

/* 카드 입력창의 경고/퇴장 버튼(.cardTypes)과 같은 박스 — 그 열에서 선수를 고르면 노란 테두리 */
.subColHead {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin-bottom: 8px;
  padding: 6px;
  border: 1px solid rgba(255, 255, 255, .2);
  border-radius: 4px;
  background: rgba(255, 255, 255, .06)
}

.subColHead.selected {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .2)
}

.subColHead span:first-child {
  color: #fff;
  font-weight: 700;
  font-size: 13px
}

.subGrid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px
}

.subCard {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 17px 4px;
  border-radius: 8px;
  border: 1px solid transparent;
  /* 기본은 테두리 없음 — 선택(out/in) 때만 색 테두리가 보인다 */
  background: rgba(255, 255, 255, .04);
  cursor: pointer;
  overflow: hidden
}

.subCard:hover {
  background: rgba(255, 255, 255, .08)
}

.subNo {
  font-weight: 700;
  font-size: 28px;
  line-height: 1
}

.subName {
  color: rgba(255, 255, 255, .65);
  font-size: 11px;
  line-height: 1.2;
  text-align: center;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 100%
}

/* 포지션 색 — TeamSelection.vue 의 .player.gk/fw/mf/df strong 색을 그대로 옮긴 것(§831행대) */
.subCard.posGK .subNo {
  color: rgba(255, 255, 255, .55)
}

.subCard.posFW .subNo {
  color: #5fb8c9
}

.subCard.posMF .subNo {
  color: #d98671
}

.subCard.posDF .subNo {
  color: #93b56a
}

.subCard.out,
.subCard.in {
  border-color: #f0b429;
  background: rgba(240, 180, 41, .18)
}

.subCard.done {
  opacity: .4;
  cursor: not-allowed
}

.subCard.done:hover {
  background: rgba(255, 255, 255, .04)
}

/* In/Out 태그 — 왼쪽 상단. TeamSelection.vue 교체 화면과 같은 위치 */
.subDoneTag {
  position: absolute;
  top: 1px;
  left: 1px;
  font-size: 7px;
  color: rgba(255, 255, 255, .5);
  border: 1px solid rgba(255, 255, 255, .2);
  border-radius: 3px;
  padding: 0 2px
}

.subHistory {
  border: 1px solid rgba(255, 255, 255, .08);
  border-radius: 6px;
  display: flex;
  flex-direction: column;
  /* 교체가 많아져도 잘리지 않게 남는 높이 안에서 스크롤한다(헤더는 고정).
     고정 높이를 고집하지 않고 남은 높이에 맞춰 줄어든다 — 우측 패널은 overflow:hidden 이라
     그러지 않으면 맨 아래 Close·목록추가 버튼이 화면 밖으로 잘린다. */
  flex: 1 1 96px;
  min-height: 96px;
  overflow-y: auto
}

.subHistHead,
.subHistRow {
  display: grid;
  grid-template-columns: 60px 64px 1fr 1fr 124px;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  font-size: 12px
}

.subHistRow {
  padding-top: 8px;
  padding-bottom: 8px
}

.subHistHead {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #1b2130;
  color: rgba(255, 255, 255, .45);
  font-weight: 600;
  border-radius: 6px 6px 0 0
}

.subHistRow {
  border-top: 1px solid rgba(255, 255, 255, .06);
  color: rgba(255, 255, 255, .8)
}

.subHistRow .hAct {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 16px;
  white-space: nowrap
}

.subHistRow.editing {
  background: rgba(240, 180, 41, .1);
  border-left: 2px solid #f0b429
}

/* 히스토리의 등번호는 이름과 붙어 보이지 않게 고정폭·굵게 구분한다.
   교체 히스토리는 행(Out/In) 색을 따르고, 카드 히스토리는 포지션 색을 쓴다. */
.histNo {
  display: inline-block;
  width: 2.4ch;
  /* 두 자리 번호까지 같은 폭 — 번호는 헤더 왼쪽에, 이름은 한 줄로 맞춘다 */
  margin-right: 6px;
  font-family: ui-monospace, monospace;
  font-weight: 700;
  text-align: left
}

.histNo.posGK {
  color: rgba(255, 255, 255, .55)
}

.histNo.posFW {
  color: #5fb8c9
}

.histNo.posMF {
  color: #d98671
}

.histNo.posDF {
  color: #93b56a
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

.subHistEmpty {
  padding: 18px;
  text-align: center;
  color: rgba(255, 255, 255, .35);
  font-size: 12px
}

.subUndo.subEditCancel {
  font-size: 12px;
  padding: 5px 18px
}

.subUndo {
  border: 1px solid rgba(255, 255, 255, .15);
  background: rgba(255, 255, 255, .05);
  color: rgba(255, 255, 255, .6);
  font-size: 12px;
  border-radius: 4px;
  padding: 4px 10px;
  cursor: pointer
}

.subUndo:hover {
  color: #fff;
  border-color: rgba(239, 68, 68, .5)
}

.subActions {
  display: flex;
  justify-content: center;
  gap: 16px;
  margin-top: auto;
  /* 남는 공간이 있으면 패널 맨 아래로 */
  padding-top: 8px
}

.subCancel,
.subQueue {
  flex: 1;
  min-width: 0;
  padding: 14px 20px;
  border-radius: 8px;
  font-size: 15px;
  font-weight: 700;
  cursor: pointer
}

.subCancel {
  border: 1px solid rgba(255, 255, 255, .18);
  background: transparent;
  color: rgba(255, 255, 255, .7)
}

.subCancel:hover {
  color: #fff;
  border-color: rgba(255, 255, 255, .4)
}

.subQueue {
  border: 1px solid rgba(240, 180, 41, .6);
  background: transparent;
  color: #f0b429
}

.subQueue:hover:not(:disabled) {
  background: rgba(240, 180, 41, .12)
}

.subQueue:disabled {
  opacity: .35;
  cursor: not-allowed
}
</style>

<style scoped>


.rangeHint {
  flex: 0 0 auto;
  text-align: center;
  padding: 4px;
  color: #9da4af;
  background: #1b1f25;
  font-size: 10px;
}

.rangeEditBar {
  display: flex;
  align-items: center;
  justify-content: center;
  /* 초 표시 · 델타 버튼 · 적용/삭제/취소 세 묶음 사이는 넓게 띄워 잘못 누르지 않게 한다. */
  gap: 48px;
  padding: 10px 6px;
  background: #302b20;
}

.rangeEditGroup {
  display: flex;
  align-items: center;
  gap: 18px;
}

.rangeEditBar button {
  border: 1px solid #b88712;
  background: #24272d;
  color: #f0b429;
  border-radius: 4px;
  padding: 8px 12px;
  font-size: 12px;
  font-weight: 800;
}

.rangeEditLabel {
  min-width: 48px;
  text-align: center;
  color: #f0b429;
  font-weight: 800;
  font-size: 13px;
}

.rangeEditBar .rangeApply {
  background: #f0b429;
  color: #161a20;
}

.rangeEditBar .rangeDelete {
  color: #ff8585;
  border-color: #a64545;
  background: #3a2024;
}

.rangeEditBar .rangeCancel {
  color: #e38b8b;
  border-color: #8d4c4c;
}

.rangeEditBar .rangeClose {
  color: rgba(255, 255, 255, .8);
  border-color: rgba(255, 255, 255, .3);
}

.trow.rangeSel {
  background: rgba(240, 180, 41, .16);
  box-shadow: inset 3px 0 #f0b429;
}

.trow.rangeAnchor {
  outline: 1px solid rgba(120, 197, 138, .8);
  outline-offset: -1px;
}

/* 수정된 기록은 배경·글자색을 바꾸지 않고 No 옆 청록색 점으로만 구분한다. */
.trow span.noCell {
  position: relative;
  overflow: visible
}

.editedDot {
  position: absolute;
  top: 50%;
  right: calc(50% + 1.4em);
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #2ec4b6;
  transform: translateY(-50%)
}
</style>
