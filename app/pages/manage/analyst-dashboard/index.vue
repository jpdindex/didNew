<script setup lang="ts">
type AnalystLevel = 'basic' | 'advanced'
type Lifecycle = 'ready' | 'H1' | 'H1_done' | 'H2' | 'H2_done' | 'final'
type Period = 'all' | 'month' | 'custom' | 'round'

type TeamCount = { teamId: string; teamName: string; count: number }
type AnalystInput = {
  gmId: string
  side: 'H' | 'A'
  date: string
  status: Lifecycle
  teamName: string
  opponentName: string
  leagueId: string
  round: number | null
  score: { home: number; away: number }
  dap: number
  /** 주 분석관 단독 입력이라 DAP 합계·평균에 들어가는지 */
  dapCounted?: boolean
  /** 경기를 펼쳤을 때 보여 주는 팀 KPI */
  kpi?: Partial<Record<'TAP' | 'DAP' | 'BAP' | 'SHOT' | 'DTP', number | null>>
  recordCount: number
  updatedAt: string | null
  role: 'primary' | 'assistant'
}
type Analyst = {
  uid: string
  name: string
  level: AnalystLevel
  matches: number
  teamInputs: number
  primaryCount: number
  assistantCount: number
  dapTotal: number
  /** DAP 평균의 분모: 주 분석관 단독 입력 수 */
  dapInputs?: number
  latestAt: string | null
  teams: TeamCount[]
  leagues?: { id: string; count: number }[]
  topDapInput: AnalystInput | null
  lowDapInput?: AnalystInput | null
  recentInputs: AnalystInput[]
}
type Dashboard = {
  summary: { analystCount: number; matchCount: number; partialMatchCount?: number; teamInputCount: number; dapTotal: number; scheduledMatchCount?: number | null }
  analysts: Analyst[]
  rounds?: number[]
  leagues?: { id: string; name: string; count: number }[]
  seasons?: { id: string; name: string; count: number }[]
  generatedAt: string
}

const { request } = useBackendApi()
const data = ref<Dashboard | null>(null)
const loading = ref(false)
const error = ref('')
const selectedUid = ref<string | null>(null)
const search = ref('')
const period = ref<Period>('all')
const dateFrom = ref('')
const dateTo = ref('')
const level = ref<'all' | AnalystLevel>('all')
const league = ref<string>('all')
const season = ref<string>('all')
const round = ref<string>('all')

const levelOptions: { value: 'all' | AnalystLevel; label: string }[] = [
  { value: 'all', label: '전체 등급' },
  { value: 'advanced', label: 'ADVANCED' },
  { value: 'basic', label: 'BASIC' },
]
// 집계된 경기가 없어도 항상 고를 수 있는 리그.
const fixedLeagues = ['LALIGA']
// 선택된 리그는 목록이 바뀌어도 메뉴에 남겨 둔다.
const leagueOptions = computed(() => {
  const leagues = data.value?.leagues ?? []
  const options = [{ value: 'all', label: '전체 리그' }, ...leagues.map(item => ({ value: item.id, label: item.name }))]
  for (const id of [...fixedLeagues, ...(league.value !== 'all' ? [league.value] : [])]) {
    if (!options.some(option => option.value === id)) options.push({ value: id, label: leagueName(id) })
  }
  return options
})

// 선택된 시즌은 목록이 바뀌어도 메뉴에 남겨 둔다. 20262027 -> 2026-27
function seasonName(id: string) {
  return id.length === 8 ? `${id.slice(0, 4)}-${id.slice(6)}` : id
}
const seasonOptions = computed(() => {
  const options = [{ value: 'all', label: '전체 시즌' }, ...(data.value?.seasons ?? []).map(item => ({ value: item.id, label: item.name }))]
  if (season.value !== 'all' && !options.some(option => option.value === season.value)) {
    options.push({ value: season.value, label: seasonName(season.value) })
  }
  return options
})

// 리그별 팀 입력 막대. EPL·라리가는 0이어도 항상 보여 주고, 다른 리그는 들어오는 대로 뒤에 붙는다.
const leagueColors: Record<string, string> = { EPL: 'var(--gold)', LALIGA: 'var(--cyan)' }
const extraLeagueColors = ['#9b8cff', '#6ff0a6', '#ff8a65', '#f06fb4']
const selectedLeagueCounts = computed(() => {
  const counts = new Map((selectedAnalyst.value?.leagues ?? []).map(item => [item.id, item.count]))
  for (const id of ['EPL', ...fixedLeagues]) if (!counts.has(id)) counts.set(id, 0)
  const total = [...counts.values()].reduce((sum, count) => sum + count, 0)
  let extra = 0
  return [...counts].map(([id, count]) => ({
    id,
    name: leagueName(id),
    count,
    share: total ? (count / total) * 100 : 0,
    color: leagueColors[id] ?? extraLeagueColors[extra++ % extraLeagueColors.length],
  }))
})

const leagueNames = ref<Record<string, string>>({})
function leagueName(id: string) {
  return leagueNames.value[id] ?? id
}
const periodOptions: { value: 'all' | 'month'; label: string }[] = [
  { value: 'all', label: '전체' },
  { value: 'month', label: '이번 달' },
]

// 선택된 라운드가 현재 목록에 없어도(데이터 갱신 등) 메뉴에서 사라지지 않게 유지한다.
const roundOptions = computed(() => {
  const rounds = new Set(data.value?.rounds ?? [])
  if (round.value !== 'all') rounds.add(Number(round.value))
  return [
    { value: 'all', label: '전체 라운드' },
    ...[...rounds].sort((a, b) => b - a).map(value => ({ value: String(value), label: `${value}R` })),
  ]
})

const analysts = computed(() => {
  const keyword = search.value.trim().toLocaleLowerCase()
  const rows = data.value?.analysts ?? []
  if (!keyword) return rows
  return rows.filter(analyst => `${analyst.name} ${analyst.uid}`.toLocaleLowerCase().includes(keyword))
})

const searchBox = ref<HTMLElement | null>(null)
const searchOpen = ref(false)

const analystSuggestions = computed(() => {
  const keyword = search.value.trim().toLocaleLowerCase()
  const rows = data.value?.analysts ?? []
  return keyword ? rows.filter(row => `${row.name} ${row.uid}`.toLocaleLowerCase().includes(keyword)) : rows
})

function pickAnalyst(analyst: Analyst) {
  search.value = analyst.name
  selectedUid.value = analyst.uid
  searchOpen.value = false
}

function clearSearch() {
  search.value = ''
  searchOpen.value = false
}

function onSearchOutside(event: PointerEvent) {
  if (searchOpen.value && searchBox.value && !searchBox.value.contains(event.target as Node)) searchOpen.value = false
}

onMounted(() => document.addEventListener('pointerdown', onSearchOutside))
onBeforeUnmount(() => document.removeEventListener('pointerdown', onSearchOutside))

const selectedAnalyst = computed(() => {
  const rows = analysts.value
  return rows.find(analyst => analyst.uid === selectedUid.value) ?? sortedAnalysts.value[0] ?? null
})

type SortKey = 'name' | 'teamInputs' | 'dap' | 'avgDap' | 'latest'
/** 기본 정렬: 팀 입력 많은 순 (같으면 DAP 순) */
const DEFAULT_SORT: SortKey = 'teamInputs'
const sortKey = ref<SortKey>(DEFAULT_SORT)
const sortDir = ref<'asc' | 'desc'>('desc')
const columns: { key: SortKey | null; label: string; align?: 'r' | 'c' }[] = [
  { key: 'name', label: '분석관' },
  { key: null, label: '주 / 부', align: 'c' },
  { key: 'teamInputs', label: '팀 입력', align: 'c' },
  { key: 'dap', label: '총 DAP', align: 'c' },
  { key: 'avgDap', label: 'DAP 평균', align: 'c' },
  { key: 'latest', label: '최근', align: 'c' },
]

function toggleSort(key: SortKey) {
  if (sortKey.value === key) sortDir.value = sortDir.value === 'desc' ? 'asc' : 'desc'
  else {
    sortKey.value = key
    sortDir.value = key === 'name' ? 'asc' : 'desc'
  }
}

/** 부 분석관이 참여한 팀은 DAP 합계·평균에서 빠진다 (주 단독 입력만 집계) */
function dapInputs(analyst: Analyst) {
  return analyst.dapInputs ?? analyst.teamInputs
}

function avgDap(analyst: Analyst) {
  const count = dapInputs(analyst)
  return count ? analyst.dapTotal / count : 0
}

/** 집계 대상 입력이 하나도 없으면 0 대신 '-' */
function dapTotalText(analyst: Analyst) {
  return dapInputs(analyst) ? formatNumber(analyst.dapTotal) : '-'
}

function avgDapText(analyst: Analyst) {
  return dapInputs(analyst) ? average(analyst.dapTotal, dapInputs(analyst), 0) : '-'
}

function sortValue(analyst: Analyst, key: SortKey): number | string {
  switch (key) {
    case 'name': return analyst.name.toLocaleLowerCase()
    case 'teamInputs': return analyst.teamInputs
    case 'dap': return analyst.dapTotal
    case 'avgDap': return avgDap(analyst)
    case 'latest': return analyst.latestAt ? new Date(analyst.latestAt).getTime() || 0 : 0
  }
}

const sortedAnalysts = computed(() => {
  const dir = sortDir.value === 'asc' ? 1 : -1
  return [...analysts.value].sort((a, b) => {
    const av = sortValue(a, sortKey.value)
    const bv = sortValue(b, sortKey.value)
    const diff = typeof av === 'string' ? av.localeCompare(String(bv), 'ko') : av - (bv as number)
    return diff * dir || b.dapTotal - a.dapTotal
  })
})

/** 이메일이면 아이디와 도메인을 나눠 아이디를 크게 보여준다 */
function splitName(name: string) {
  const at = name.indexOf('@')
  return at > 0 ? { main: name.slice(0, at), sub: name.slice(at) } : { main: name, sub: '' }
}

const IDLE_DAYS = 14
function daysSince(value: string | null) {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const start = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  return Math.max(0, Math.round((start(new Date()) - start(date)) / 86400000))
}

function relativeDay(value: string | null) {
  const days = daysSince(value)
  if (days === null) return '-'
  if (days === 0) return '오늘'
  if (days === 1) return '어제'
  if (days < 30) return `${days}일 전`
  return formatDate(value)
}

function isIdle(value: string | null) {
  const days = daysSince(value)
  return days === null || days >= IDLE_DAYS
}

const showAllTeams = ref(false)
watch(selectedUid, () => { showAllTeams.value = false })

// 최근 참여 경기: 누르면 바로 아래에 팀 KPI를 펼친다 (한 번에 한 경기만)
const detailKpis = ['TAP', 'DAP', 'BAP', 'SHOT', 'DTP'] as const
const openInput = ref<string | null>(null)
watch(() => selectedAnalyst.value?.uid, () => { openInput.value = null })

function inputKey(input: AnalystInput) {
  return `${input.gmId}_${input.side}_${input.role}`
}

async function toggleInput(input: AnalystInput, event: MouseEvent) {
  const item = (event.currentTarget as HTMLElement).parentElement
  openInput.value = openInput.value === inputKey(input) ? null : inputKey(input)
  await nextTick()
  // 맨 아래 경기를 펼쳐도 상세가 화면 밖에 숨지 않게 한다.
  if (openInput.value) item?.scrollIntoView({ block: 'nearest' })
}

function inputKpiText(input: AnalystInput, key: typeof detailKpis[number]) {
  const value = input.kpi?.[key] ?? (key === 'DAP' ? input.dap : null)
  return value === null ? '-' : formatNumber(value)
}


type Kpi = { label: string; value: number; unit: string; note: string; total?: number; progress?: number }
const kpis = computed<Kpi[]>(() => {
  const summary = data.value?.summary
  const rows = data.value?.analysts ?? []
  const analystCount = summary?.analystCount ?? 0
  const matchCount = summary?.matchCount ?? 0
  const teamInputCount = summary?.teamInputCount ?? 0
  const dapTotal = summary?.dapTotal ?? 0
  const advanced = rows.filter(row => row.level === 'advanced').length
  const recent = rows.filter(row => (daysSince(row.latestAt) ?? Infinity) < 7).length
  const partial = summary?.partialMatchCount ?? 0
  // 라운드 선택 시 분모 = 현재 리그·시즌 필터 기준 일정에 잡힌 경기 수 (경기당 2팀).
  const roundMatches = summary?.scheduledMatchCount ?? 0
  const roundTeams = roundMatches * 2
  const inRound = appliedRound.value !== null && roundMatches > 0
  const percent = (value: number, total: number) => Math.min(100, Math.round((value / total) * 100))
  return [
    { label: '활동 분석관', value: analystCount, unit: '명', note: `ADV ${advanced} · BASIC ${rows.length - advanced} · 7일 내 활동 ${recent}명` },
    inRound
      ? { label: '분석 경기', value: matchCount, total: roundMatches, unit: '경기', progress: percent(matchCount, roundMatches), note: `${appliedRound.value}R 진행률 ${percent(matchCount, roundMatches)}% · 남은 경기 ${Math.max(0, roundMatches - matchCount)}개` }
      : { label: '분석 경기', value: matchCount, unit: '경기', note: partial ? `양 팀 입력 완료 · 한 팀만 입력 ${partial}경기` : '양 팀 입력 완료 기준' },
    inRound
      ? { label: '팀 입력', value: teamInputCount, total: roundTeams, unit: '팀', progress: percent(teamInputCount, roundTeams), note: `${appliedRound.value}R 진행률 ${percent(teamInputCount, roundTeams)}% · 남은 팀 ${Math.max(0, roundTeams - teamInputCount)}개` }
      : { label: '팀 입력', value: teamInputCount, unit: '건', note: `1인당 평균 ${average(teamInputCount, analystCount)}건` },
    { label: '총 DAP', value: dapTotal, unit: '', note: `팀 입력당 평균 ${average(dapTotal, teamInputCount, 0)}` },
  ]
})

const selectedStats = computed(() => {
  const analyst = selectedAnalyst.value
  if (!analyst) return []
  return [
    { label: '팀 입력', value: formatNumber(analyst.teamInputs), roles: { primary: analyst.primaryCount, assistant: analyst.assistantCount } },
    { label: '총 DAP', value: dapTotalText(analyst), accent: true },
    { label: 'DAP 평균', value: avgDapText(analyst) },
  ]
})

const selectedTeamMax = computed(() => Math.max(1, ...(selectedAnalyst.value?.teams.map(team => team.count) ?? [])))

const generatedLabel = computed(() => {
  if (!data.value?.generatedAt) return ''
  const date = new Date(data.value.generatedAt)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString('ko-KR', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
})

function average(total: number, count: number, digits = 1) {
  if (!count) return '0'
  return new Intl.NumberFormat('ko-KR', { maximumFractionDigits: digits }).format(total / count)
}

function formatNumber(value: number) {
  return new Intl.NumberFormat('ko-KR').format(value)
}

function formatDate(value: string | null) {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString('ko-KR', { month: 'short', day: 'numeric' })
}

// 최고·최저 DAP·최근 참여 경기 — YY.MM.DD · 라운드
function inputDateRound(input: AnalystInput) {
  const date = input.date.length === 8 ? `${input.date.slice(2, 4)}.${input.date.slice(4, 6)}.${input.date.slice(6, 8)}` : '-'
  return `${date} · ${input.round ?? '-'}R`
}

function toDateInput(date: Date) {
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function selectPeriod(value: 'all' | 'month') {
  period.value = value
  round.value = 'all'
  const today = new Date()
  if (value === 'all') {
    dateFrom.value = ''
    dateTo.value = ''
  } else {
    dateFrom.value = toDateInput(new Date(today.getFullYear(), today.getMonth(), 1))
    dateTo.value = toDateInput(today)
  }
  load()
}

/** 라운드와 날짜 기간은 함께 걸면 결과가 비기 쉬워 하나만 적용한다 */
function onRoundChange(value: string) {
  dateFrom.value = ''
  dateTo.value = ''
  period.value = value === 'all' ? 'all' : 'round'
  load()
}

function onCustomDate(range: { from: string; to: string }) {
  dateFrom.value = range.from
  dateTo.value = range.to
  round.value = 'all'
  period.value = range.from || range.to ? 'custom' : 'all'
  load()
}

function selectAnalyst(analyst: Analyst) {
  selectedUid.value = analyst.uid
}

/** 현재 선택된 기간/라운드 조건을 사람이 읽을 수 있게 */
function currentFilterLabel() {
  const scope = [
    ...(league.value !== 'all' ? [leagueName(league.value)] : []),
    ...(season.value !== 'all' ? [seasonName(season.value)] : []),
  ]
  const leaguePart = scope.length ? `${scope.join(' · ')} · ` : ''
  if (round.value !== 'all') return `${leaguePart}${round.value}R`
  if (period.value === 'month') return `${leaguePart}이번 달`
  if (period.value === 'custom') return leaguePart + ([dateFrom.value, dateTo.value].filter(Boolean).map(v => v.slice(5).replace('-', '.')).join(' ~ ') || '기간 지정')
  return scope.length ? scope.join(' · ') : '전체 기간'
}
const pendingLabel = ref('')
const appliedLabel = ref('')
/** 화면에 표시 중인 데이터가 어느 라운드 기준인지 (전체면 null) */
const appliedRound = ref<string | null>(null)
let loadSeq = 0

async function load() {
  const seq = ++loadSeq
  loading.value = true
  pendingLabel.value = currentFilterLabel()
  const requestRound = round.value !== 'all' ? round.value : null
  error.value = ''
  try {
    const params = new URLSearchParams()
    if (dateFrom.value.trim()) params.set('date_from', dateFrom.value.trim())
    if (dateTo.value.trim()) params.set('date_to', dateTo.value.trim())
    if (level.value !== 'all') params.set('level', level.value)
    if (league.value !== 'all') params.set('league', league.value)
    if (season.value !== 'all') params.set('season', season.value)
    if (round.value !== 'all') {
      params.set('round_from', round.value)
      params.set('round_to', round.value)
    }
    const suffix = params.size ? `?${params}` : ''
    const result = await request<Dashboard>(`/api/v1/match-input/analyst-dashboard${suffix}`)
    // 연달아 바꾼 경우 마지막 요청의 결과만 반영한다.
    if (seq !== loadSeq) return
    data.value = result
    for (const item of result.leagues ?? []) leagueNames.value[item.id] = item.name
    appliedLabel.value = pendingLabel.value
    appliedRound.value = requestRound
    if (!data.value.analysts.some(analyst => analyst.uid === selectedUid.value)) {
      selectedUid.value = null
    }
  } catch (caught) {
    if (seq !== loadSeq) return
    data.value = null
    error.value = caught instanceof Error ? caught.message : '분석관 운영 데이터를 불러오지 못했습니다.'
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

function resetFilters() {
  sortKey.value = DEFAULT_SORT
  sortDir.value = 'desc'
  period.value = 'all'
  dateFrom.value = ''
  dateTo.value = ''
  level.value = 'all'
  league.value = 'all'
  season.value = 'all'
  round.value = 'all'
  search.value = ''
  load()
}

onMounted(load)
</script>

<template>
  <div class="page">
    <div class="frame">
      <header class="topBar">
        <NuxtLink class="backBtn" to="/manage">← 데이터 관리</NuxtLink>
        <div class="titleBlock">
          <h1>분석관 데이터 입력현황</h1>
        </div>
        <div class="headerActions">
          <span v-if="generatedLabel" class="stamp">{{ generatedLabel }} 기준</span>
          <button class="refreshBtn" type="button" :disabled="loading" @click="load">{{ loading ? '갱신 중…' : '새로고침' }}</button>
        </div>
      </header>

      <section class="toolbar" aria-label="대시보드 필터">
        <DateRangePicker :from="dateFrom" :to="dateTo" :active="period === 'custom'" @change="onCustomDate" />
        <div class="periodChips" role="group" aria-label="기간">
          <button
            v-for="option in periodOptions"
            :key="option.value"
            type="button"
            class="chip"
            :class="{ active: period === option.value }"
            @click="selectPeriod(option.value)"
          >{{ option.label }}</button>
        </div>
        <SelectMenu v-model="league" :options="leagueOptions" width="148px" aria-label="리그" :class="{ roundActive: league !== 'all' }" @change="load" />
        <SelectMenu v-model="season" :options="seasonOptions" width="128px" aria-label="시즌" :class="{ roundActive: season !== 'all' }" @change="load" />
        <SelectMenu v-model="round" :options="roundOptions" width="112px" aria-label="라운드" :class="{ roundActive: round !== 'all' }" @change="onRoundChange" />
        <SelectMenu v-model="level" :options="levelOptions" aria-label="등급" @change="load" />
        <div ref="searchBox" class="searchBox" :class="{ open: searchOpen }">
          <svg class="searchIcon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5" /><path d="m10.5 10.5 3 3" /></svg>
          <input
            v-model.trim="search"
            class="searchInput"
            type="text"
            placeholder="분석관 검색"
            role="combobox"
            aria-autocomplete="list"
            :aria-expanded="searchOpen"
            @focus="searchOpen = true"
            @input="searchOpen = true"
            @keydown.esc="searchOpen = false"
          >
          <button v-if="search" type="button" class="clearBtn" aria-label="검색어 지우기" @click="clearSearch">×</button>
          <button type="button" class="caretBtn" aria-label="목록 열기" @click="searchOpen = !searchOpen">
            <svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 4.5 6 7.5 9 4.5" /></svg>
          </button>
          <div v-if="searchOpen" class="suggest" role="listbox">
            <template v-if="analystSuggestions.length">
              <p class="suggestGroup">분석관 <span>{{ analystSuggestions.length }}</span></p>
              <button v-for="analyst in analystSuggestions" :key="analyst.uid" type="button" role="option" class="suggestItem" @click="pickAnalyst(analyst)">
                <span class="suggestMain">{{ analyst.name }}</span>
              </button>
            </template>
            <p v-if="!analystSuggestions.length" class="suggestEmpty">일치하는 분석관이 없습니다.</p>
          </div>
        </div>
        <button class="resetBtn" type="button" @click="resetFilters">초기화</button>
      </section>

      <div class="loadBar" :class="{ on: loading }" aria-hidden="true"><i /></div>
      <p v-if="error" class="error">{{ error }}</p>

      <section class="kpiGrid" :class="{ busy: loading && data }" aria-label="운영 요약">
        <article v-for="kpi in kpis" :key="kpi.label" class="kpi">
          <span class="kpiLabel">{{ kpi.label }}</span>
          <strong>{{ formatNumber(kpi.value) }}<small v-if="kpi.total" class="kpiTotal">/ {{ kpi.total }}</small><small v-if="kpi.unit">{{ kpi.unit }}</small></strong>
          <i v-if="kpi.progress !== undefined" class="kpiProgress"><em :style="{ width: `${kpi.progress}%` }" /></i>
          <span class="kpiNote">{{ kpi.note }}</span>
        </article>
      </section>

      <section class="workspace" :class="{ busy: loading && data }">
        <p v-if="loading && data" class="busyPill" role="status"><i class="spinner" />{{ pendingLabel }} 기준으로 집계하는 중…</p>
        <div class="panel tablePanel">
          <div class="panelHeader">
            <h2>분석관<small v-if="appliedLabel" class="appliedTag">{{ appliedLabel }}</small></h2>
            <p class="dapRule">총 DAP·평균은 단독 입력만 반영</p>
            <span>{{ analysts.length }}명</span>
          </div>
          <div v-if="loading && !data" class="empty">운영 데이터를 집계하고 있습니다.</div>
          <div v-else-if="analysts.length === 0" class="empty">선택한 조건에 참여 이력이 없습니다.</div>
          <div v-else class="analystTable" role="table">
            <div class="tableHead" role="row">
              <span class="c">#</span>
              <template v-for="col in columns" :key="col.label">
                <button
                  v-if="col.key"
                  type="button"
                  class="sortBtn"
                  :class="[col.align, { active: sortKey === col.key }]"
                  :aria-sort="sortKey === col.key ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'"
                  @click="toggleSort(col.key)"
                >{{ col.label }}<svg class="sortIcon" viewBox="0 0 8 12" aria-hidden="true"><path class="up" :class="{ on: sortKey === col.key && sortDir === 'asc' }" d="M4 1 7 5H1Z" /><path class="down" :class="{ on: sortKey === col.key && sortDir === 'desc' }" d="M4 11 1 7h6Z" /></svg></button>
                <span v-else :class="col.align">{{ col.label }}</span>
              </template>
            </div>
            <button
              v-for="(analyst, index) in sortedAnalysts"
              :key="analyst.uid"
              class="analystRow"
              :class="{ selected: analyst.uid === selectedAnalyst?.uid }"
              type="button"
              role="row"
              @click="selectAnalyst(analyst)"
            >
              <b class="rank" :class="{ top: index < 3 && sortKey === DEFAULT_SORT && sortDir === 'desc' }">{{ index + 1 }}</b>
              <span class="identity">
                <span class="nameStack">
                  <strong>{{ splitName(analyst.name).main }}</strong>
                  <small v-if="splitName(analyst.name).sub">{{ splitName(analyst.name).sub }}</small>
                </span>
                <em class="level" :class="analyst.level">{{ analyst.level === 'advanced' ? 'ADV' : 'BASIC' }}</em>
              </span>
              <span class="num roles">{{ analyst.primaryCount }}<i>/</i>{{ analyst.assistantCount }}</span>
              <span class="num">{{ analyst.teamInputs }}</span>
              <span class="dap">
                <b>{{ dapTotalText(analyst) }}</b>
              </span>
              <span class="num soft">{{ avgDapText(analyst) }}</span>
              <span class="lastSeen" :class="{ idle: isIdle(analyst.latestAt) }">{{ relativeDay(analyst.latestAt) }}</span>
            </button>
          </div>
        </div>

        <aside class="panel detailPanel" aria-label="선택 분석관 상세">
          <template v-if="selectedAnalyst">
            <div class="detailTitle">
              <div class="detailName">
                <h2>{{ splitName(selectedAnalyst.name).main }}<span v-if="splitName(selectedAnalyst.name).sub">{{ splitName(selectedAnalyst.name).sub }}</span></h2>
                <small :class="{ idle: isIdle(selectedAnalyst.latestAt) }">최근 참여 {{ formatDate(selectedAnalyst.latestAt) }} · {{ relativeDay(selectedAnalyst.latestAt) }}</small>
              </div>
              <em class="level" :class="selectedAnalyst.level">{{ selectedAnalyst.level === 'advanced' ? 'ADVANCED' : 'BASIC' }}</em>
            </div>

            <div class="statGrid">
              <div v-for="stat in selectedStats" :key="stat.label" class="stat" :class="{ accent: stat.accent }">
                <span>{{ stat.label }}</span><strong>{{ stat.value }}</strong>
                <!-- 주·부 분석관 횟수는 막대 대신 숫자로 -->
                <small v-if="stat.roles" class="statRoles">
                  <em class="primary">주 <b>{{ stat.roles.primary }}</b></em>
                  <em class="assistant" :class="{ zero: !stat.roles.assistant }">부 <b>{{ stat.roles.assistant }}</b></em>
                </small>
              </div>
            </div>

            <!-- 팀 입력을 리그별로 나눈 막대 -->
            <div class="leagueBlock">
              <div class="leagueLabels">
                <span v-for="item in selectedLeagueCounts" :key="item.id" :class="{ zero: !item.count }">
                  <i class="dot" :style="{ background: item.color }" />{{ item.name }} <b>{{ item.count }}</b>
                </span>
              </div>
              <div class="meter">
                <i v-for="item in selectedLeagueCounts" :key="item.id" :style="{ width: `${item.share}%`, '--c': item.color }" />
              </div>
            </div>

            <section v-if="selectedAnalyst.topDapInput" class="dapRange">
              <div class="dapExtreme high">
                <span>최고 DAP</span>
                <b>{{ selectedAnalyst.topDapInput.teamName }} <i>vs</i> <em>{{ selectedAnalyst.topDapInput.opponentName }}</em><small>{{ inputDateRound(selectedAnalyst.topDapInput) }}</small></b>
                <strong><small v-if="selectedAnalyst.topDapInput.dapCounted === false" class="collabTag">협업</small>{{ formatNumber(selectedAnalyst.topDapInput.dap) }}</strong>
              </div>
              <div v-if="selectedAnalyst.lowDapInput" class="dapExtreme low">
                <span>최저 DAP</span>
                <b>{{ selectedAnalyst.lowDapInput.teamName }} <i>vs</i> <em>{{ selectedAnalyst.lowDapInput.opponentName }}</em><small>{{ inputDateRound(selectedAnalyst.lowDapInput) }}</small></b>
                <strong><small v-if="selectedAnalyst.lowDapInput.dapCounted === false" class="collabTag">협업</small>{{ formatNumber(selectedAnalyst.lowDapInput.dap) }}</strong>
              </div>
            </section>

            <section class="detailSection">
              <div class="detailHeading"><h3>담당 팀</h3><span>{{ selectedAnalyst.teams.length }}개 팀</span></div>
              <div class="teamList">
                <div v-for="team in (showAllTeams ? selectedAnalyst.teams : selectedAnalyst.teams.slice(0, 5))" :key="team.teamId" class="teamLine">
                  <span class="teamName">{{ team.teamName }}</span>
                  <i class="teamBar"><em :style="{ width: `${(team.count / selectedTeamMax) * 100}%` }" /></i>
                  <b>{{ team.count }}회</b>
                </div>
              </div>
              <button v-if="selectedAnalyst.teams.length > 5" type="button" class="moreBtn" @click="showAllTeams = !showAllTeams">
                {{ showAllTeams ? '접기' : `나머지 ${selectedAnalyst.teams.length - 5}개 팀 보기` }}
              </button>
            </section>

            <section class="detailSection">
              <div class="detailHeading"><h3>최근 참여 경기</h3><span>{{ selectedAnalyst.recentInputs.length }}건</span></div>
              <p v-if="!selectedAnalyst.recentInputs.length" class="recentEmpty">참여 기록이 없습니다.</p>
              <div class="recentList">
                <div v-for="input in selectedAnalyst.recentInputs" :key="inputKey(input)" class="recentItem" :class="{ open: openInput === inputKey(input) }">
                  <button type="button" class="recentRow" :aria-expanded="openInput === inputKey(input)" @click="toggleInput(input, $event)">
                  <span class="recentDate">{{ inputDateRound(input) }}</span>
                  <span class="recentMatch">
                    <!-- 점수는 담당 팀 쪽을 먼저 적어 팀명 순서와 맞춘다. -->
                    <b><span class="recentOwn">{{ input.teamName }}</span> <span class="recentScore">{{ input.side === 'A' ? input.score.away : input.score.home }}:{{ input.side === 'A' ? input.score.home : input.score.away }}</span> <span class="recentOpp">{{ input.opponentName }}</span></b>
                  </span>
                  <span class="recentMeta">
                    <em :class="input.role">{{ input.role === 'primary' ? '주' : '부' }}</em>
                    <b :class="{ uncounted: input.dapCounted === false }">{{ formatNumber(input.dap) }}</b>
                    <svg class="recentCaret" viewBox="0 0 12 12" aria-hidden="true"><path d="M3 4.5 6 7.5 9 4.5" /></svg>
                  </span>
                  </button>
                  <dl v-if="openInput === inputKey(input)" class="recentKpis">
                    <div v-for="key in detailKpis" :key="key"><dt>{{ key }}</dt><dd>{{ inputKpiText(input, key) }}</dd></div>
                  </dl>
                </div>
              </div>
            </section>

            <p class="uid">계정 ID · {{ selectedAnalyst.uid }}</p>
          </template>
          <div v-else class="empty detailEmpty">분석관을 선택하세요.</div>
        </aside>
      </section>
    </div>
  </div>
</template>

<style scoped>
/* 사이버 HUD 톤: 짙은 남색 바탕 + 시안 테두리, 잘린 모서리 패널, LED 세그먼트 막대 (글로우 없음) */
.page {
  --bg: #04080e; --panel: #0a131d; --panel2: #0d1a27; --line: rgba(80,190,235,.14); --line2: rgba(80,190,235,.3);
  --text: #e8f6ff; --muted: rgba(196,226,242,.62); --faint: rgba(160,205,228,.42);
  --gold: #ffc23d; --goldSoft: rgba(255,194,61,.13); --cyan: #39d0f5; --cyanSoft: rgba(57,208,245,.13);
  --red: #ff4d6a;
  position: relative; width: 1280px; height: 800px; box-sizing: border-box; overflow: hidden; color: var(--text); padding: 20px 28px 20px;
  background:
    radial-gradient(ellipse 70% 45% at 50% -8%, rgba(30,150,210,.22), transparent 70%),
    radial-gradient(ellipse 50% 40% at 100% 110%, rgba(20,110,170,.14), transparent 70%),
    repeating-linear-gradient(0deg, rgba(57,208,245,.025) 0 1px, transparent 1px 4px),
    var(--bg);
}
.frame { max-width: 1440px; height: 100%; margin: 0 auto; display: flex; flex-direction: column; min-height: 0; }

/* 헤더 */
.topBar { flex: none; display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 20px; padding-bottom: 14px; background: linear-gradient(90deg, transparent, rgba(57,208,245,.6) 50%, transparent) bottom / 100% 1px no-repeat; }
.titleBlock { text-align: center; }
.titleBlock h1 { margin: 0; font-size: 24px; font-weight: 800; letter-spacing: .06em; }
.titleBlock p { margin: 4px 0 0; color: var(--cyan); font-size: 11px; font-weight: 700; letter-spacing: .18em; opacity: .75; }
.backBtn { justify-self: start; color: var(--muted); font-size: 14px; font-weight: 700; text-decoration: none; }
.backBtn:active { color: var(--cyan); }
.headerActions { justify-self: end; display: flex; align-items: center; gap: 12px; }
.stamp { color: var(--faint); font-size: 12px; font-variant-numeric: tabular-nums; letter-spacing: .04em; }
.refreshBtn, .resetBtn { height: 36px; padding: 0 14px; border: 1px solid var(--line2); border-radius: 3px; background: rgba(10,25,38,.8); color: var(--text); font: inherit; font-size: 13px; font-weight: 700; cursor: pointer; clip-path: polygon(8px 0, 100% 0, 100% calc(100% - 8px), calc(100% - 8px) 100%, 0 100%, 0 8px); }
.refreshBtn { border-color: rgba(57,208,245,.7); background: linear-gradient(180deg, rgba(57,208,245,.2), rgba(57,208,245,.06)); color: var(--cyan); }
.refreshBtn:active, .resetBtn:active { background: rgba(57,208,245,.28); }
.refreshBtn:disabled { opacity: .5; cursor: wait; }

/* 필터 */
.toolbar { flex: none; display: flex; align-items: center; gap: 8px; padding: 12px 0; }
.toolbar :deep(.trigger) { border-color: var(--line2); border-radius: 3px; background: rgba(10,22,34,.9); }
.toolbar :deep(.trigger.open), .toolbar :deep(.trigger.active) { border-color: var(--cyan); box-shadow: 0 0 0 1px rgba(57,208,245,.25); }
.toolbar :deep(.menu), .toolbar :deep(.popover) { border-color: var(--line2); border-radius: 4px; background: #08121c; box-shadow: 0 18px 40px rgba(0,0,0,.6); }
.periodChips { display: flex; padding: 3px; border: 1px solid var(--line2); border-radius: 3px; background: rgba(10,22,34,.9); }
.chip { height: 30px; padding: 0 12px; border: 0; border-radius: 2px; background: transparent; color: var(--muted); font: inherit; font-size: 13px; font-weight: 700; cursor: pointer; white-space: nowrap; }
.chip.active { background: linear-gradient(180deg, #4fdcff, #1fa9d6); color: #02121c; }
.roundActive :deep(.trigger) { border-color: var(--cyan); color: var(--cyan); }
.searchInput { height: 36px; box-sizing: border-box; padding: 0 10px; border: 1px solid var(--line2); border-radius: 3px; background: rgba(10,22,34,.9); color: var(--text); font: inherit; font-size: 13px; color-scheme: dark; }
.searchBox { position: relative; flex: 1; min-width: 180px; }
.searchIcon { position: absolute; top: 50%; left: 11px; width: 15px; height: 15px; transform: translateY(-50%); fill: none; stroke: var(--cyan); stroke-width: 1.5; stroke-linecap: round; pointer-events: none; opacity: .7; }
.searchBox .searchInput { width: 100%; padding: 0 64px 0 34px; }
.searchInput:focus { outline: none; }
.searchBox.open .searchInput { border-color: var(--cyan); box-shadow: 0 0 0 1px rgba(57,208,245,.25); }
.clearBtn, .caretBtn { position: absolute; top: 50%; width: 28px; height: 28px; transform: translateY(-50%); border: 0; border-radius: 3px; background: transparent; color: var(--muted); font: inherit; font-size: 18px; line-height: 1; cursor: pointer; display: grid; place-items: center; }
.clearBtn { right: 34px; }
.caretBtn { right: 4px; }
.clearBtn:active, .caretBtn:active { background: rgba(57,208,245,.18); }
.caretBtn svg { width: 12px; height: 12px; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; transition: transform .15s; }
.searchBox.open .caretBtn { color: var(--cyan); }
.searchBox.open .caretBtn svg { transform: rotate(180deg); }
.suggest { position: absolute; top: calc(100% + 6px); left: 0; right: 0; z-index: 50; max-height: 360px; overflow-y: auto; padding: 6px; border: 1px solid var(--line2); border-radius: 4px; background: #08121c; box-shadow: 0 18px 40px rgba(0,0,0,.6); }
.suggestGroup { display: flex; gap: 6px; margin: 6px 10px 4px; color: var(--cyan); font-size: 11px; font-weight: 800; letter-spacing: .12em; opacity: .8; }
.suggestGroup span { color: var(--muted); font-weight: 600; }
.suggestItem { display: flex; align-items: center; justify-content: space-between; gap: 12px; width: 100%; min-height: 40px; padding: 0 10px; border: 0; border-radius: 3px; background: transparent; color: var(--text); font: inherit; text-align: left; cursor: pointer; }
.suggestItem:active { background: rgba(57,208,245,.18); }
@media (hover: hover) { .suggestItem:hover { background: rgba(57,208,245,.08); } .clearBtn:hover, .caretBtn:hover { color: var(--text); } }
.suggestMain { overflow: hidden; font-size: 13px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.suggestEmpty { margin: 0; padding: 18px 10px; color: var(--muted); font-size: 13px; text-align: center; }
.loadBar { flex: none; position: relative; height: 2px; margin: -6px 0 10px; overflow: hidden; background: transparent; }
.loadBar.on { background: rgba(57,208,245,.12); }
.loadBar i { position: absolute; top: 0; bottom: 0; left: -40%; width: 40%; background: var(--cyan); opacity: 0; }
.loadBar.on i { opacity: 1; animation: loadSlide 1s ease-in-out infinite; }
@keyframes loadSlide { to { left: 100%; } }
.kpiGrid, .workspace { transition: opacity .15s; }
.busy { opacity: .4; pointer-events: none; }
.workspace.busy { opacity: 1; }
.workspace.busy > .panel { opacity: .4; }
.busyPill { position: absolute; top: 72px; left: 50%; z-index: 5; transform: translateX(-50%); display: flex; align-items: center; gap: 8px; margin: 0; padding: 10px 16px; border: 1px solid var(--cyan); border-radius: 3px; background: #08121c; color: var(--cyan); font-size: 13px; font-weight: 700; white-space: nowrap; box-shadow: 0 12px 30px rgba(0,0,0,.5); }
.spinner { width: 14px; height: 14px; border: 2px solid rgba(57,208,245,.25); border-top-color: var(--cyan); border-radius: 50%; animation: spin .7s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.appliedTag { margin-left: 8px !important; padding: 2px 7px; border: 1px solid rgba(57,208,245,.45); border-radius: 2px; background: var(--cyanSoft); color: var(--cyan) !important; font-size: 11px !important; font-weight: 800 !important; letter-spacing: .04em; }
.error { margin: 0 0 12px; padding: 10px 12px; border: 1px solid rgba(255,77,106,.4); border-radius: 3px; background: rgba(255,77,106,.08); color: #ff8a9c; font-size: 13px; }

/* 잘린 모서리 패널 공통 */
.kpi, .panel {
  position: relative; border: 1px solid var(--line2); border-radius: 0;
  background: linear-gradient(180deg, rgba(16,34,50,.92), rgba(8,18,28,.95));
  box-shadow: inset 0 1px 0 rgba(120,220,255,.12);
  clip-path: polygon(14px 0, 100% 0, 100% calc(100% - 14px), calc(100% - 14px) 100%, 0 100%, 0 14px);
}
/* 잘린 모서리 사선 */
.kpi::before, .panel::before { content: ''; position: absolute; top: 0; left: 0; width: 20px; height: 20px; background: linear-gradient(135deg, transparent 9px, var(--cyan) 9px 10.5px, transparent 10.5px); pointer-events: none; z-index: 3; }

/* KPI */
.kpiGrid { flex: none; display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 12px; }
.kpi { display: grid; gap: 4px; padding: 12px 18px; }
.kpiLabel { color: var(--cyan); font-size: 12px; font-weight: 800; letter-spacing: .1em; opacity: .85; }
.kpi strong { font-size: 30px; line-height: 1.1; font-weight: 800; font-variant-numeric: tabular-nums; letter-spacing: -.01em; }
.kpi strong small { margin-left: 4px; color: var(--muted); font-size: 15px; font-weight: 700; }
.kpiNote { color: var(--faint); font-size: 12px; }
.kpi strong small.kpiTotal { color: var(--faint); font-size: 18px; font-weight: 700; }
/* LED 세그먼트 막대 */
.kpiProgress { display: block; height: 6px; overflow: hidden; background: repeating-linear-gradient(90deg, rgba(57,208,245,.12) 0 7px, transparent 7px 9px); }
.kpiProgress em { display: block; height: 100%; background: repeating-linear-gradient(90deg, var(--cyan) 0 7px, transparent 7px 9px); transition: width .3s; }
.kpi:last-child { border-color: rgba(255,194,61,.45); }
.kpi:last-child::before { background: linear-gradient(135deg, transparent 9px, var(--gold) 9px 10.5px, transparent 10.5px); }
.kpi:last-child .kpiLabel { color: var(--gold); }
.kpi:last-child strong { color: var(--gold); }

/* 패널 공통 */
.workspace { position: relative; flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(0, 1.85fr) minmax(340px, 1fr); gap: 14px; }
.panel { min-height: 0; overflow: hidden; }
.tablePanel { display: flex; flex-direction: column; }
.analystTable { flex: 1; min-height: 0; overflow-x: hidden; overflow-y: auto; overscroll-behavior: contain; }
.detailPanel { overflow-y: auto; overscroll-behavior: contain; }
.panelHeader { flex: none; display: flex; justify-content: space-between; align-items: center; padding: 16px 18px 16px 24px; border-bottom: 1px solid var(--line); background: linear-gradient(90deg, rgba(57,208,245,.1), transparent 60%); }
.panelHeader h2 { position: relative; margin: 0; font-size: 15px; letter-spacing: .06em; }
.panelHeader h2::before { content: ''; position: absolute; top: 2px; bottom: 2px; left: -10px; width: 3px; background: var(--cyan); }
.panelHeader h2 small { margin-left: 6px; color: var(--faint); font-size: 12px; font-weight: 600; }
/* 협업(부 참여) 경기는 분석관별 DAP 합계·평균에서 빠진다는 안내 */
.dapRule { margin: 0 12px 0 auto; color: var(--faint); font-size: 11px; font-weight: 600; white-space: nowrap; }
.panelHeader > span { color: var(--cyan); font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums; }
.empty { min-height: 240px; display: grid; place-items: center; color: var(--muted); font-size: 13px; letter-spacing: .04em; }

/* 순위 표 */
.tableHead, .analystRow { display: grid; grid-template-columns: 24px minmax(150px, 1.4fr) minmax(56px, .7fr) minmax(52px, .7fr) minmax(72px, .7fr) minmax(76px, .7fr) minmax(72px, .8fr); gap: 12px; align-items: center; box-sizing: border-box; width: 100%; }
.tableHead { position: sticky; top: 0; z-index: 2; padding: 6px 18px; background: #0a1723; color: rgba(140,205,232,.6); border-bottom: 1px solid var(--line2); font-size: 12px; font-weight: 800; letter-spacing: .06em; }
.tableHead .r { text-align: right; }
.tableHead .c { text-align: center; }
.sortBtn { position: relative; justify-self: start; display: inline-flex; align-items: center; gap: 3px; min-height: 32px; margin: 0 -6px; padding: 0 6px; border: 0; border-radius: 2px; background: transparent; color: inherit; font: inherit; cursor: pointer; white-space: nowrap; }
.sortBtn.r { justify-self: end; }
.sortBtn.c { justify-self: center; }
/* 화살표는 열 사이 간격에 띄워 글자 정렬이 숫자와 맞도록 한다 */
.sortIcon { position: absolute; top: 50%; left: calc(100% - 4px); width: 7px; height: 11px; transform: translateY(-50%); }
.sortIcon path { fill: currentColor; opacity: .3; }
.sortIcon path.on { fill: var(--cyan); opacity: 1; }
.sortBtn.active { color: var(--cyan); }
.sortBtn:active { background: rgba(57,208,245,.16); }
.analystRow { position: relative; width: 100%; min-height: 52px; padding: 8px 18px; border: 0; border-bottom: 1px solid var(--line); background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.analystRow:last-child { border-bottom: 0; }
.analystRow:active { background: rgba(57,208,245,.12); }
@media (hover: hover) { .analystRow:hover { background: rgba(57,208,245,.05); } }
.analystRow.selected { background: linear-gradient(90deg, rgba(57,208,245,.22), rgba(57,208,245,.04) 70%); box-shadow: inset 3px 0 0 var(--cyan), inset 0 1px 0 rgba(57,208,245,.35), inset 0 -1px 0 rgba(57,208,245,.35); }
.rank { color: var(--faint); font-size: 13px; font-weight: 800; text-align: center; font-variant-numeric: tabular-nums; }
.rank.top { color: var(--gold); }
.identity { display: flex; align-items: center; gap: 8px; min-width: 0; }
.nameStack { display: grid; min-width: 0; }
.nameStack strong, .nameStack small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nameStack strong { color: var(--text); font-size: 14px; font-weight: 700; }
.nameStack small { margin-top: 1px; color: var(--faint); font-size: 11px; }
.num.soft { color: rgba(206,232,246,.72); font-weight: 600; }
.lastSeen { color: rgba(206,232,246,.72); font-size: 12px; text-align: center; white-space: nowrap; }
.lastSeen.idle { color: var(--red); }
.num { color: var(--text); font-size: 14px; font-weight: 700; text-align: center; font-variant-numeric: tabular-nums; }
.roles i { margin: 0 3px; color: var(--faint); font-style: normal; font-weight: 400; }
.dap { text-align: center; }
.dap b { color: var(--gold); font-size: 15px; font-variant-numeric: tabular-nums; }
.topTeam { overflow: hidden; color: rgba(206,232,246,.82); font-size: 13px; text-overflow: ellipsis; white-space: nowrap; }
.topTeam small { margin-left: 6px; color: var(--faint); font-size: 12px; }
.level { flex: none; padding: 3px 6px; border-radius: 2px; font-size: 10px; font-style: normal; font-weight: 800; letter-spacing: .08em; }
.level.advanced { background: var(--goldSoft); color: var(--gold); box-shadow: inset 0 0 0 1px rgba(255,194,61,.45); }
.level.basic { background: var(--cyanSoft); color: var(--cyan); box-shadow: inset 0 0 0 1px rgba(57,208,245,.45); }
.identity .level.advanced { background: transparent; color: var(--faint); box-shadow: inset 0 0 0 1px var(--line2); }

/* 상세 */
.detailTitle { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; padding: 18px 18px 18px 24px; border-bottom: 1px solid var(--line); background: linear-gradient(90deg, rgba(57,208,245,.1), transparent 60%); }
.detailName { min-width: 0; }
.detailName h2 { margin: 0; overflow: hidden; font-size: 18px; letter-spacing: .04em; text-overflow: ellipsis; white-space: nowrap; }
.detailName h2 span { color: var(--faint); font-size: 13px; font-weight: 600; }
.detailName small { display: block; margin-top: 4px; color: var(--muted); font-size: 12px; }
.detailName small.idle { color: var(--red); }
.moreBtn { width: 100%; min-height: 36px; margin-top: 8px; border: 1px dashed var(--line2); border-radius: 2px; background: transparent; color: var(--cyan); font: inherit; font-size: 12px; font-weight: 700; cursor: pointer; }
.moreBtn:active { background: rgba(57,208,245,.14); }
.recentEmpty { margin: 0; padding: 12px 0; color: var(--faint); font-size: 12px; }
.statGrid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin: 16px 18px 0; }
.stat { display: grid; gap: 4px; padding: 12px 10px; border: 1px solid var(--line); background: rgba(57,208,245,.05); clip-path: polygon(8px 0, 100% 0, 100% 100%, 0 100%, 0 8px); }
.stat span { color: var(--cyan); font-size: 11px; font-weight: 700; letter-spacing: .06em; opacity: .8; }
.stat strong { font-size: 19px; font-variant-numeric: tabular-nums; }
.stat.accent { border-color: rgba(255,194,61,.35); background: rgba(255,194,61,.06); }
.stat.accent span { color: var(--gold); }
.stat.accent strong { color: var(--gold); }
.statRoles { display: flex; gap: 8px; color: var(--muted); font-size: 11px; font-weight: 700; }
.statRoles em { padding: 1px 6px; border-radius: 2px; font-style: normal; white-space: nowrap; }
/* 리그 막대 색(금색·하늘색)과 겹치지 않게 주·부는 흰색 계열 명암으로 구분 */
.statRoles em.primary { background: rgba(232,242,248,.9); color: #08121c; }
.statRoles em.assistant { box-shadow: inset 0 0 0 1px rgba(232,242,248,.35); color: var(--text); }
.statRoles b { margin-left: 2px; font-variant-numeric: tabular-nums; }
.statRoles em.zero { opacity: .45; }
.leagueBlock { padding: 14px 18px 0; }
.leagueLabels { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-bottom: 8px; color: var(--muted); font-size: 12px; }
.leagueLabels span { white-space: nowrap; }
.leagueLabels span.zero { opacity: .5; }
.leagueLabels b { margin-left: 4px; color: var(--text); font-variant-numeric: tabular-nums; }
.dot { display: inline-block; width: 8px; height: 8px; margin-right: 6px; vertical-align: 0; }
.meter { display: flex; height: 8px; overflow: hidden; background: repeating-linear-gradient(90deg, rgba(57,208,245,.1) 0 7px, transparent 7px 9px); }
.meter i { height: 100%; background: repeating-linear-gradient(90deg, var(--c) 0 7px, transparent 7px 9px); }
.dapRange { display: grid; gap: 6px; margin: 16px 18px 0; }
.dapExtreme { display: grid; grid-template-columns: 52px minmax(0, 1fr) auto; align-items: center; gap: 10px; padding: 11px 14px; border-left: 3px solid transparent; }
.dapExtreme.high { border-left-color: var(--gold); background: linear-gradient(90deg, rgba(255,194,61,.16), rgba(255,194,61,.03)); }
.dapExtreme.low { border-left-color: rgba(160,205,228,.4); background: linear-gradient(90deg, rgba(160,205,228,.08), transparent); }
.dapExtreme span { font-size: 11px; font-weight: 800; white-space: nowrap; letter-spacing: .04em; }
.dapExtreme.high span, .dapExtreme.high strong { color: var(--gold); }
.dapExtreme.low span, .dapExtreme.low strong { color: rgba(206,232,246,.7); }
.dapExtreme b { overflow: hidden; font-size: 13px; text-overflow: ellipsis; white-space: nowrap; }
.dapExtreme i { color: var(--faint); font-style: normal; font-weight: 400; }
/* 내가 입력한 팀이 아닌 상대 팀 이름은 작게 */
.dapExtreme em { font-size: 9px; font-style: normal; }
.dapExtreme small { margin-left: 6px; color: var(--faint); font-size: 11px; font-weight: 600; }
.dapExtreme strong { font-size: 17px; font-variant-numeric: tabular-nums; }
/* 부 분석관이 함께 입력해 총 DAP·평균에는 빠진 경기 */
.dapExtreme .collabTag { margin: 0 8px 0 0; padding: 2px 6px; border-radius: 2px; background: var(--cyanSoft); color: var(--cyan); box-shadow: inset 0 0 0 1px rgba(57,208,245,.45); font-size: 11px; font-weight: 800; vertical-align: 3px; }
.detailSection { margin-top: 18px; padding: 0 18px; }
.detailHeading { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; padding-bottom: 6px; border-bottom: 1px solid var(--line); }
.detailHeading h3 { margin: 0; color: var(--cyan); font-size: 12px; letter-spacing: .1em; }
.detailHeading span { color: var(--faint); font-size: 12px; }
.teamList { display: grid; gap: 8px; }
.teamLine { display: grid; grid-template-columns: 96px minmax(0, 1fr) 36px; align-items: center; gap: 10px; font-size: 12px; }
.teamName { overflow: hidden; color: rgba(206,232,246,.85); text-overflow: ellipsis; white-space: nowrap; }
.teamBar { display: block; height: 6px; overflow: hidden; background: repeating-linear-gradient(90deg, rgba(255,194,61,.1) 0 5px, transparent 5px 7px); }
.teamBar em { display: block; height: 100%; background: repeating-linear-gradient(90deg, var(--gold) 0 5px, transparent 5px 7px); }
.teamLine b { color: var(--text); text-align: right; font-variant-numeric: tabular-nums; }
.recentRow { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; gap: 10px; width: 100%; min-height: 44px; padding: 10px 0; border: 0; background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; touch-action: manipulation; }
.recentRow:active { background: var(--cyanSoft); }
.recentItem { border-top: 1px solid var(--line); }
.recentItem:first-child { border-top: 0; }
.recentCaret { width: 12px; height: 12px; fill: none; stroke: var(--faint); stroke-width: 1.5; }
.recentItem.open .recentCaret { stroke: var(--cyan); transform: rotate(180deg); }
.recentKpis { display: grid; grid-template-columns: repeat(5, 1fr); margin: 0 0 12px; padding: 10px 0; border: 1px solid var(--line); background: rgba(57,208,245,.05); }
.recentKpis div { display: grid; gap: 4px; text-align: center; }
.recentKpis div + div { border-left: 1px solid var(--line); }
.recentKpis dt { color: var(--cyan); font-size: 11px; font-weight: 700; letter-spacing: .06em; opacity: .8; }
.recentKpis dd { margin: 0; font-size: 16px; font-weight: 800; font-variant-numeric: tabular-nums; }
.recentDate { color: var(--text); font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; white-space: nowrap; }
.recentMatch { display: flex; align-items: center; min-width: 0; }
.recentMatch b { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; font-weight: 600; }
/* 분석관이 담당한 팀은 시안, 상대 팀은 흐리게 */
.recentMatch b { color: var(--muted); }
/* 상대 팀은 작게 — 담당 팀과 점수가 먼저 보이도록 */
.recentOpp { font-size: 11px; }
.recentOwn { color: var(--cyan); font-weight: 800; }
.recentScore { margin: 0 4px; font-weight: 800; font-variant-numeric: tabular-nums; color: #fff; }
.recentMeta { display: flex; align-items: center; gap: 8px; }
.recentMeta em { padding: 2px 6px; border-radius: 2px; font-size: 11px; font-style: normal; font-weight: 800; }
.recentMeta em.primary { background: var(--goldSoft); color: var(--gold); box-shadow: inset 0 0 0 1px rgba(255,194,61,.45); }
.recentMeta em.assistant { background: var(--cyanSoft); color: var(--cyan); box-shadow: inset 0 0 0 1px rgba(57,208,245,.45); }
.recentMeta b { min-width: 34px; color: var(--text); font-size: 13px; text-align: right; font-variant-numeric: tabular-nums; }
/* 부 분석관이 참여해 DAP 합계·평균에서 빠진 경기 */
.recentMeta b.uncounted { color: var(--faint); font-weight: 600; }
.uid { margin: 14px 0 0; padding: 12px 18px; border-top: 1px solid var(--line); color: var(--faint); font-size: 11px; letter-spacing: .04em; word-break: break-all; }
.detailEmpty { min-height: 480px; }

@media (max-width: 980px) {
  .page { padding: 18px; overflow-y: auto; }
  .frame { height: auto; }
  .analystTable, .detailPanel { overflow: visible; }
  .toolbar { flex-wrap: wrap; }
  .kpiGrid { grid-template-columns: repeat(2, 1fr); }
  .workspace { grid-template-columns: 1fr; }
}
</style>
