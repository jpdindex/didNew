<script setup lang="ts">
import { calendarFixture as parseCalendarFixture, calendarTimeZone, type CalendarEvent, type CalendarComparison } from '~/utils/calendarFixtures'

const emit = defineEmits<{ import: [events: CalendarEvent[]]; update: [event: CalendarEvent]; close: [] }>()
const props = defineProps<{
  leagueId: string; leagueLabel: string
  compareEvent: (event: CalendarEvent) => CalendarComparison
  updatingEventId: string; updatesDisabled: boolean; updateErrors: Record<string, string>
}>()
const { request } = useBackendApi()
function calendarFixture(event: CalendarEvent) {
  return parseCalendarFixture(event, calendarTimeZone(props.leagueId))
}
const config = useRuntimeConfig()
const defaultUrl = computed(() => props.leagueId === 'EPL'
  ? 'https://calendar.google.com/calendar/ical/ff483dd3b2aba6daf453c8693574e2f3f07ef8445a274541b95f3bd97bed6e21%40group.calendar.google.com/public/basic.ics'
  : props.leagueId === 'LALIGA' ? String(config.public.laLigaCalendarUrl || '').trim() || 'https://calendar.google.com/calendar/ical/33d4e5093988de90f54fe1e9dac9abf83936dc45c82f63f85edd643ff7832026%40group.calendar.google.com/public/basic.ics' : '')
const url = useState<string>(`calendar-source-${props.leagueId}`, () => defaultUrl.value)
// Hot reload can retain an empty state created before the league URL was configured.
// Fill it when opening the panel without overwriting a non-empty custom address.
if (!url.value?.trim()) url.value = defaultUrl.value
const busy = ref(false)
const error = ref('')
const notice = ref('')
const events = ref<CalendarEvent[]>([])
const selected = ref<string[]>([])
const roundOverrides = ref<Record<string, string>>({})
const batchRound = ref('')
const editableEvents = computed(() => events.value.map(event => ({
    ...event, roundOverride: roundOverrides.value[event.id]?.trim(),
})))
function eventRoundKey(event: CalendarEvent) {
  const round = calendarFixture(event).round
  return /^[1-9]\d?$/.test(round) ? round : 'unset'
}
const roundOptions = computed(() => [...new Set(editableEvents.value.map(eventRoundKey))]
  .sort((a, b) => a === b ? 0 : a === 'unset' ? 1 : b === 'unset' ? -1 : Number(a) - Number(b)))
watch(roundOptions, options => {
  if (!options.includes(batchRound.value)) batchRound.value = options[0] || ''
}, { immediate: true })
watch(batchRound, () => { selected.value = []; error.value = '' })
const matchingRoundEvents = computed(() => editableEvents.value.filter(event => eventRoundKey(event) === batchRound.value))
const comparisonRows = computed(() => matchingRoundEvents.value.map(event => ({ event, comparison: props.compareEvent(event) })))
const roundIndex = computed(() => roundOptions.value.indexOf(batchRound.value))
function moveRound(direction: number) {
  const round = roundOptions.value[roundIndex.value + direction]
  if (round) batchRound.value = round
}

function addRound() {
  error.value = ''
  if (!/^[1-9]\d?$/.test(batchRound.value.trim())) { error.value = '라운드는 1~99 사이의 정수로 입력하세요.'; return }
  if (!matchingRoundEvents.value.length) {
    error.value = `조회한 기간에 R${batchRound.value.trim()} 경기가 없습니다. 조회 기간을 넓히거나 경기별 라운드를 확인하세요.`
    return
  }
  // Select by the actual round, not by the checkboxes or an assigned batch number.
  importEvents(matchingRoundEvents.value)
}
function importSelected() {
  importEvents(editableEvents.value.filter(event => selected.value.includes(event.id)))
}
function importEvents(chosen: CalendarEvent[]) {
  error.value = ''
  if (chosen.some(event => event.roundOverride && !/^[1-9]\d?$/.test(event.roundOverride))) {
    error.value = '라운드는 1~99 사이의 정수로 입력하세요.'
    return
  }
  emit('import', chosen)
}
const from = ref(new Date().toISOString().slice(0, 10))
const until = ref(new Date(Date.now() + 28 * 86400000).toISOString().slice(0, 10))
watch([url, from, until], () => { events.value = []; selected.value = []; roundOverrides.value = {}; error.value = ''; notice.value = '' })

async function loadEvents() {
  error.value = ''; notice.value = ''; events.value = []; selected.value = []; roundOverrides.value = {}; batchRound.value = ''
  if (!from.value || !until.value || from.value > until.value) { error.value = '조회 기간을 확인해 주세요.'; return }
  busy.value = true
  try {
    const result = await request<{ events: CalendarEvent[]; skipped: number }>('/api/v1/calendar-import/public-ical', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: url.value.trim(), start: from.value, end: until.value, leagueId: props.leagueId }),
      signal: AbortSignal.timeout(30000),
    })
    events.value = result.events.filter(event => {
      const fixture = calendarFixture(event)
      return fixture.homeName && fixture.awayName
    })
    if (!events.value.length) notice.value = '선택한 기간에 공개된 일정이 없습니다. 기간과 캘린더 공개 상태를 확인하세요.'
    if (result.skipped) notice.value += ` 반복 일정 또는 시간대가 불명확한 일정 ${result.skipped}개는 제외했습니다.`
  } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}
</script>

<template>
  <section class="calendarPanel" aria-label="공개 캘린더에서 경기 불러오기">
    <div class="panelTitle"><h2>공개 캘린더에서 불러오기</h2><button :disabled="busy" @click="emit('close')">닫기</button></div>
    <p>{{ props.leagueLabel }} 일정을 {{ props.leagueId === 'LALIGA' ? '스페인 본토' : '영국' }} 현지 시간으로 불러옵니다. 계정 연결 없이 조회하며, 확인 후 저장하세요.</p>
    <p v-if="!url.trim()" class="warning">{{ props.leagueLabel }}의 iCal 공개 주소를 입력하세요.</p>
    <details class="calendarSourceSettings" :open="!url.trim()">
      <summary>캘린더 주소 확인·변경</summary>
      <label class="urlField">iCal 형식의 공개 주소<input v-model="url" type="url" :disabled="busy" placeholder="https://calendar.google.com/calendar/ical/…/public/basic.ics"></label>
    </details>
    <div class="calendarFilters">
      <label>시작일<input v-model="from" type="date" :disabled="busy"></label>
      <label>종료일<input v-model="until" type="date" :disabled="busy"></label>
      <button :disabled="busy || !url.trim()" @click="loadEvents">{{ busy ? '불러오는 중…' : '일정 불러오기' }}</button>
    </div>
    <p v-if="error" role="alert" class="warning">{{ error }}</p>
    <p v-if="notice" role="status" class="warning">{{ notice }}</p>
    <template v-if="events.length">
      <div class="selectionActions">
        <label>라운드 <select v-model="batchRound" :disabled="busy" aria-label="캘린더 목록 라운드"><option v-for="round in roundOptions" :key="round" :value="round">{{ round === 'unset' ? '라운드 미지정' : `R${round}` }}</option></select></label>
        <button :disabled="busy || batchRound === 'unset' || !matchingRoundEvents.length" @click="addRound">라운드 추가 ({{ matchingRoundEvents.length }}개)</button>
        <span>현재 라운드 {{ matchingRoundEvents.length }}개 · 조회 전체 {{ events.length }}개</span>
      </div>
      <div class="selectionActions">
        <button @click="selected = matchingRoundEvents.map(e => e.id)">현재 라운드 전체 선택</button><button @click="selected = []">선택 해제</button>
      </div>
      <div class="events">
        <div v-for="{ event, comparison } in comparisonRows" :key="event.id" class="event" :class="{ scheduleChanged: comparison.status === 'changed' }">
          <input v-model="selected" type="checkbox" :value="event.id" :aria-label="`${event.summary || '일정'} 선택`">
          <span>{{ calendarFixture(event).date }} {{ calendarFixture(event).kickoffTime || '시간 미정' }}</span>
          <div class="eventDescription">
            <strong>{{ event.summary || '(제목 없음)' }}</strong>
            <small v-if="comparison.status === 'changed'" class="previousSchedule">기존 {{ comparison.previousDate }} {{ comparison.previousKickoffTime || '시간 미정' }} → {{ calendarFixture(event).date }} {{ calendarFixture(event).kickoffTime }}</small>
            <small v-if="props.updateErrors[event.id]" class="warning" role="alert">{{ props.updateErrors[event.id] }}</small>
          </div>
          <label class="eventRound">라운드 <input class="roundInput" :value="roundOverrides[event.id] ?? calendarFixture(event).round" inputmode="numeric" maxlength="2" placeholder="미지정" :aria-label="`${event.summary || '일정'} 라운드`" @input="roundOverrides[event.id] = ($event.target as HTMLInputElement).value"></label>
          <div class="comparisonAction">
            <button v-if="comparison.status === 'changed'" class="updateSchedule" :disabled="props.updatesDisabled || busy" @click="emit('update', event)">{{ props.updatingEventId === event.id ? '수정 중…' : '수정' }}</button>
            <small v-else-if="comparison.status === 'registered'" class="registeredSchedule">등록됨</small>
            <small v-else-if="comparison.status === 'review'" class="warning">{{ comparison.message }}</small>
            <small v-else>신규</small>
          </div>
        </div>
      </div>
      <nav class="roundPagination" aria-label="캘린더 라운드 이동">
        <button :disabled="roundIndex <= 0" @click="batchRound = roundOptions[0]!">&lt;&lt; 맨 앞으로</button>
        <button :disabled="roundIndex <= 0" @click="moveRound(-1)">&lt; 이전</button>
        <span>{{ batchRound === 'unset' ? '라운드 미지정' : `R${batchRound}` }}</span>
        <button :disabled="roundIndex >= roundOptions.length - 1" @click="moveRound(1)">다음 &gt;</button>
        <button :disabled="roundIndex >= roundOptions.length - 1" @click="batchRound = roundOptions[roundOptions.length - 1]!">맨 뒤로 &gt;&gt;</button>
      </nav>
      <button :disabled="busy || !selected.length" @click="importSelected">선택한 {{ selected.length }}개 경기 입력 칸에 채우기</button>
    </template>
  </section>
</template>

<style scoped>
.eventDescription{flex:1;min-width:0;display:flex;flex-direction:column;gap:6px}.previousSchedule{color:#ffc56b;font-size:12px}.scheduleChanged{background:rgba(240,180,41,.06)}.comparisonAction{width:110px;flex-shrink:0;text-align:center}.registeredSchedule{color:#82bb98}.updateSchedule{border-color:#f0b429;color:#f0b429}
.selectionActions select{margin-left:8px;background:#202731;color:#eee;border:1px solid #526573;border-radius:4px;padding:9px;color-scheme:dark}.roundPagination{display:flex;align-items:center;justify-content:center;gap:12px;margin:16px 0}.roundPagination button{font-family:inherit;font-size:13px;font-weight:600;line-height:20px}.roundPagination span{min-width:70px;text-align:center;color:#a4c6d4}
.calendarSourceSettings{color:#a4c6d4}.calendarSourceSettings summary{cursor:pointer;width:fit-content;font-size:12px}.calendarSourceSettings[open] summary{margin-bottom:10px}.calendarSourceSettings input{width:100%;min-width:0;box-sizing:border-box}
.roundInput{width:68px;box-sizing:border-box;background:#202731;color:#eee;border:1px solid #526573;border-radius:4px;padding:8px}.eventRound{margin-left:auto;display:flex;align-items:center;gap:8px;white-space:nowrap}.event strong{flex:1;min-width:0}
.calendarPanel{margin:16px 0;padding:18px;border:1px solid #4c8593;border-radius:6px;background:#122029;color:#ddd;font-size:13px}.panelTitle{display:flex;align-items:center;justify-content:space-between}h2{margin:0;font-size:17px}.calendarPanel p{line-height:1.6}.calendarFilters,.selectionActions{display:flex;flex-wrap:wrap;align-items:end;gap:12px;margin-top:16px}.calendarFilters label,.urlField{display:flex;flex-direction:column;gap:6px}button,input[type=date],input[type=url]{background:#202731;color:#eee;border:1px solid #526573;border-radius:4px;padding:9px}button{cursor:pointer}button:disabled{opacity:.45;cursor:default}.warning{color:#ffc56b}.events{max-height:300px;overflow:auto;margin:16px 0}.event{display:flex;align-items:center;gap:12px;padding:10px;border-bottom:1px solid #34404a}.event span{min-width:155px;color:#a4c6d4}input{color-scheme:dark}
</style>
