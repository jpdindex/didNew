<script setup lang="ts">
import { doc, getDoc } from 'firebase/firestore'
import { canAccessManagement } from '~/utils/managementAccess'
import { FIFA_ASSOCIATIONS } from '~/data/fifaAssociations'
import { emptyPlayerRegistration, emptyPlayerNumberChange, type PlayerRegistration, type PlayerRegistrationRequest, type PlayerNumberChange } from '~/types/playerRegistration'
import type { PlayerDoc } from '~/types/schema'
import { fetchPlayerContracts, type PlayerContract } from '~/utils/playerContracts'

const { $auth, $db, $authReady } = useNuxtApp()
const { request } = useBackendApi()
const route = useRoute()
const manager = computed(() => canAccessManagement($auth.currentUser?.email))
const items = ref<PlayerRegistrationRequest[]>([])
const filter = ref('pending')
const listTab = ref<'requests' | 'approved'>('requests')
const selectedLeague = ref<'EPL' | 'LALIGA'>('EPL')
const excelSelection = ref<string[]>([])
const expandedApprovedId = ref('')
const approvedPlayer = ref<PlayerDoc | null>(null)
const approvedContracts = ref<PlayerContract[]>([])
const approvedDetailLoading = ref(false)
const approvedDetailError = ref('')
let approvedDetailRequestId = 0
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const message = ref('')
const editing = ref(false)
const active = ref<PlayerRegistrationRequest | null>(null)
const form = ref(emptyPlayerRegistration())
const numberForm = ref(emptyPlayerNumberChange())
const requestType = ref<'REGISTRATION' | 'NUMBER_CHANGE'>('REGISTRATION')
const newMenuOpen = ref(false)
const isNumberChange = computed(() => requestType.value === 'NUMBER_CHANGE')
const requestTitle = computed(() => isNumberChange.value ? '등번호 변경 요청' : '새 선수 등록 요청')
const reviewAction = ref<'approve' | 'edit'>('approve')
const existingPlayerId = ref('')
const duplicatePlayerId = ref('')
type Duplicate = { id: string; name: string; nameFull?: string; birth?: string; currentTeamId?: string }
const duplicates = ref<Duplicate[]>([])
const duplicateChecked = ref(false)
const statuses: Record<string, string> = { pending: '검토 대기', approved: '등록 완료' }
const leagues = [{ id: 'EPL', name: '프리미어리그' }, { id: 'LALIGA', name: '라리가' }] as const
const visible = computed(() => items.value.filter(i => i.payload.leagueId === selectedLeague.value && (!filter.value || i.status === filter.value)))
const pendingCount = computed(() => items.value.filter(i => i.status === 'pending').length)
const leagueCounts = computed(() => Object.fromEntries(leagues.map(league => [league.id, items.value.filter(item =>
  item.payload.leagueId === league.id && (listTab.value === 'requests'
    ? !filter.value || item.status === filter.value
    : item.status === 'approved' && item.requestType !== 'NUMBER_CHANGE' && !!item.playerId)).length])))
function formatDateTime(value?: string) {
  if (!value) return '날짜 미상'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '날짜 미상'
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(date).replaceAll('-', '.')
}
const approvedByDate = computed(() => {
  const groups = new Map<string, PlayerRegistrationRequest[]>()
  for (const item of items.value) {
    if (item.status !== 'approved' || item.requestType === 'NUMBER_CHANGE' || !item.playerId || item.payload.leagueId !== selectedLeague.value) continue
    const day = formatDateTime(item.reviewedAt).slice(0, 10)
    groups.set(day, [...(groups.get(day) || []), item])
  }
  return [...groups].sort(([a], [b]) => b.localeCompare(a)).map(([day, players]) => ({ day, players }))
})
const selectableApproved = computed(() => approvedByDate.value.flatMap(group => group.players).filter(item => !item.excelCompletedAt))
watch(selectedLeague, () => { excelSelection.value = []; closeApprovedDetail() })
watch(listTab, closeApprovedDetail)
const editable = computed(() => !active.value || (manager.value && active.value.status === 'pending'))

const expandedApprovedItem = computed(() => items.value.find(item => item.id === expandedApprovedId.value) ?? null)
const approvedDetail = computed(() => {
  const item = expandedApprovedItem.value
  if (!item || item.requestType === 'NUMBER_CHANGE') return null
  const payload = item.payload as PlayerRegistration
  const targetDate = payload.fromDate.replaceAll('-', '.')
  const contract = approvedContracts.value.find(row => row.teamId === payload.teamId
    && row.competitionType !== 'national'
    && (!targetDate || (row.from.replaceAll('-', '.') <= targetDate && (!row.to || row.to.replaceAll('-', '.') >= targetDate))))
  const player = approvedPlayer.value
  const nationCode = player?.nation || payload.nation || ''
  const association = FIFA_ASSOCIATIONS.find(row => row.code === nationCode)
  return {
    playerId: item.playerId || '-', name: player?.name || payload.name,
    requestName: payload.name, nameDiffers: Boolean(player && player.name.trim() !== payload.name.trim()),
    nameEn: player?.nameEn || payload.nameEn || '-', nameFull: player?.nameFull || payload.nameFull || '-',
    birth: player?.birth || payload.birth || '-',
    nation: association?.nameKr || nationCode || '-', nationEn: association?.nameEn || '-', nationCode: nationCode || '-',
    height: player?.height != null ? `${player.height} cm` : payload.height != null ? `${payload.height} cm` : '-',
    foot: ({ L: '왼발', R: '오른발', B: '양발' } as Record<string, string>)[player?.foot || payload.foot] || '-',
    team: item.teamName || payload.teamId, teamId: payload.teamId,
    league: item.leagueName || payload.leagueId, season: `${payload.seasonId.slice(0, 4)}/${payload.seasonId.slice(6)}`,
    no: contract?.no || payload.no || '-', pos: contract?.pos || payload.pos || '-',
    contractFrom: contract?.from || payload.fromDate || '-', contractTo: contract ? contract.to || '진행 중' : '-',
    requestFrom: payload.fromDate || '-', kind: ({ NEW: '신규', YOUTH: '유스', TRANSFER: '이적', LOAN: '임대' } as Record<string, string>)[payload.kind] || payload.kind,
    note: payload.note, sourceUrl: payload.sourceUrl,
    usingRequestValues: !player || !contract,
  }
})

function closeApprovedDetail() {
  approvedDetailRequestId += 1
  expandedApprovedId.value = ''
  approvedPlayer.value = null
  approvedContracts.value = []
  approvedDetailLoading.value = false
  approvedDetailError.value = ''
}

async function toggleApprovedDetail(item: PlayerRegistrationRequest) {
  if (!item.playerId) return
  if (expandedApprovedId.value === item.id) { closeApprovedDetail(); return }
  const requestId = ++approvedDetailRequestId
  expandedApprovedId.value = item.id
  approvedPlayer.value = null
  approvedContracts.value = []
  approvedDetailError.value = ''
  approvedDetailLoading.value = true
  try {
    const [snapshot, contracts] = await Promise.all([
      getDoc(doc($db, 'players', item.playerId)),
      fetchPlayerContracts($db, item.playerId),
    ])
    if (requestId !== approvedDetailRequestId) return
    if (!snapshot.exists()) throw new Error('선수 DB에서 해당 p_id를 찾을 수 없습니다.')
    approvedPlayer.value = snapshot.data() as PlayerDoc
    approvedContracts.value = contracts
  } catch (e) {
    if (requestId === approvedDetailRequestId) approvedDetailError.value = e instanceof Error ? e.message : '선수 정보를 불러오지 못했습니다.'
  } finally {
    if (requestId === approvedDetailRequestId) approvedDetailLoading.value = false
  }
}

watch(form, () => { duplicates.value = []; existingPlayerId.value = ''; duplicateChecked.value = false }, { deep: true })
watch(duplicatePlayerId, () => { duplicates.value = []; existingPlayerId.value = ''; duplicateChecked.value = false })
watch(() => [form.value.leagueId, form.value.seasonId, form.value.teamId], () => {
  numberForm.value.leagueId = form.value.leagueId
  numberForm.value.seasonId = form.value.seasonId
  numberForm.value.teamId = form.value.teamId
})

function requestLabel(item: PlayerRegistrationRequest) { return item.requestType === 'NUMBER_CHANGE' ? '등번호 변경' : '신규 선수 등록' }
function playerLabel(item: PlayerRegistrationRequest) {
  return item.requestType === 'NUMBER_CHANGE' ? item.playerName || (item.payload as PlayerNumberChange).playerId : (item.payload as PlayerRegistration).name
}
function requestDetail(item: PlayerRegistrationRequest) {
  if (item.requestType === 'NUMBER_CHANGE') {
    const payload = item.payload as PlayerNumberChange
    return `${payload.currentNo || '미등록'} → ${payload.newNo}번 · 변경 ${payload.changeDate || '날짜 미입력'}`
  }
  const payload = item.payload as PlayerRegistration
  return `${payload.nameFull} · ${payload.no}번 / ${payload.pos} · 적용 ${payload.fromDate || '미입력'}`
}

async function load() {
  loading.value = true
  error.value = ''
  try { items.value = (await request<{ requests: PlayerRegistrationRequest[] }>('/api/v1/player-requests')).requests }
  catch (e) { error.value = e instanceof Error ? e.message : '목록을 불러오지 못했습니다.' }
  finally { loading.value = false }
}

async function completeExcel() {
  if (!excelSelection.value.length) return
  busy.value = true; error.value = ''; message.value = ''
  try {
    await request('/api/v1/player-requests/excel-complete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ requestIds: excelSelection.value }) })
    excelSelection.value = []
    await load()
    message.value = '선택한 선수의 엑셀 정리 완료 상태를 저장했습니다.'
  } catch (e) { error.value = e instanceof Error ? e.message : '엑셀 완료 처리에 실패했습니다.' }
  finally { busy.value = false }
}

async function deletePendingRequest() {
  const item = active.value
  if (!manager.value || !item || item.status !== 'pending') return
  if (!window.confirm(`${playerLabel(item)}의 등록 요청을 삭제할까요?`)) return
  busy.value = true; error.value = ''; message.value = ''
  try {
    await request(`/api/v1/player-requests/${encodeURIComponent(item.id)}`, { method: 'DELETE' })
    editing.value = false; active.value = null
    await load(); message.value = '등록 요청을 삭제했습니다.'
  } catch (e) { error.value = e instanceof Error ? e.message : '요청 삭제에 실패했습니다.' }
  finally { busy.value = false }
}

async function startNew(type: 'REGISTRATION' | 'NUMBER_CHANGE' = 'REGISTRATION') {
  newMenuOpen.value = false
  requestType.value = type
  active.value = null
  form.value = emptyPlayerRegistration()
  numberForm.value = emptyPlayerNumberChange()
  duplicatePlayerId.value = ''
  error.value = ''; message.value = ''
  const matchId = String(route.query.matchId || '')
  if (matchId && !matchId.includes('/')) {
    try {
      const match = (await getDoc(doc($db, 'matches', matchId))).data()
      if (!match) throw new Error('해당 경기를 찾을 수 없습니다.')
      form.value = { ...form.value, matchId, leagueId: match.leagueId, seasonId: match.seasonId,
        teamId: route.query.team === 'away' ? match.awayTeamId : match.homeTeamId }
    } catch (e) { error.value = e instanceof Error ? e.message : '경기 정보를 불러오지 못했습니다.'; return }
  }
  editing.value = true
}

function open(item: PlayerRegistrationRequest) {
  duplicatePlayerId.value = ''
  newMenuOpen.value = false
  active.value = item
  requestType.value = item.requestType || 'REGISTRATION'
  if (item.requestType === 'NUMBER_CHANGE') {
    const payload = item.payload as PlayerNumberChange
    form.value = { ...emptyPlayerRegistration(), leagueId: payload.leagueId, seasonId: payload.seasonId, teamId: payload.teamId }
    numberForm.value = { ...payload }
  } else form.value = { ...(item.payload as PlayerRegistration) }
  reviewAction.value = 'approve'
  error.value = ''; message.value = ''; editing.value = true
}

async function submit() {
  if (!form.value.teamId) { error.value = '목록에서 팀을 선택하세요.'; return }
  if (!isNumberChange.value && !form.value.no) { error.value = '목록에서 등번호를 선택하세요.'; return }
  if (!isNumberChange.value && !form.value.nation) { error.value = '국적을 목록에서 선택하세요.'; return }
  if (isNumberChange.value && (!numberForm.value.playerId || !numberForm.value.contractId)) { error.value = '선수와 시즌 소속을 확인하세요.'; return }
  busy.value = true; error.value = ''; message.value = ''
  try {
    await request('/api/v1/player-requests', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(isNumberChange.value ? numberForm.value : form.value) })
    selectedLeague.value = (isNumberChange.value ? numberForm.value.leagueId : form.value.leagueId) as 'EPL' | 'LALIGA'
    listTab.value = 'requests'; editing.value = false; filter.value = 'pending'; await load(); message.value = '요청을 제출했습니다. 관리자 승인 후 DB에 반영됩니다.'
  } catch (e) { error.value = e instanceof Error ? e.message : '요청에 실패했습니다.' }
  finally { busy.value = false }
}

async function checkDuplicates() {
  busy.value = true; error.value = ''
  duplicateChecked.value = false; duplicates.value = []; existingPlayerId.value = ''
  try {
    duplicates.value = (await request<{ players: Duplicate[] }>('/api/v1/player-requests/duplicates', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...form.value, lookupPlayerId: duplicatePlayerId.value.trim() }),
    })).players
    duplicateChecked.value = true
  } catch (e) { error.value = e instanceof Error ? e.message : '중복 확인에 실패했습니다.' }
  finally { busy.value = false }
}

async function review(action: 'approve' | 'edit') {
  if (!active.value) return
  if (isNumberChange.value && action === 'approve' && !numberForm.value.changeDate) { error.value = '승인 전에 등번호 변경 날짜를 확인해 입력하세요.'; return }
  if (!isNumberChange.value && action === 'approve' && !duplicateChecked.value) { error.value = '승인 전에 기존 선수 중복 확인을 눌러주세요.'; return }
  if (!isNumberChange.value && action === 'approve' && duplicates.value.length && !existingPlayerId.value) { error.value = '영문 FULLNAME이 일치하는 기존 선수의 p_id를 선택하세요.'; return }
  if (!form.value.teamId) { error.value = '목록에서 팀을 선택하세요.'; return }
  if (!isNumberChange.value && !form.value.no) { error.value = '목록에서 등번호를 선택하세요.'; return }
  busy.value = true; error.value = ''; message.value = ''
  try {
    await request(`/api/v1/player-requests/${active.value.id}/review`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, version: active.value.version, payload: isNumberChange.value ? numberForm.value : form.value, existingPlayerId: isNumberChange.value ? '' : existingPlayerId.value }) })
    editing.value = false; await load(); message.value = action === 'approve' ? '승인하여 선수 DB에 반영했습니다.' : '수정 내용을 저장했습니다. 요청은 승인 대기로 유지됩니다.'
  } catch (e) { error.value = e instanceof Error ? e.message : '검토 처리에 실패했습니다.' }
  finally { busy.value = false }
}

// 대기방에서 들어온 경우 대기방으로 돌아간다. 바로 이전 기록이 대기방이면 history back 으로
// 돌아가 기록이 쌓이지 않게 하고, 새로고침 등으로 기록이 없으면 넘겨받은 주소로 교체한다.
const router = useRouter()
const lobbyPath = computed(() => {
  const from = String(route.query.from ?? '')
  return from.startsWith('/TeamSelection') ? from : ''
})
function goBack() {
  const target = lobbyPath.value || '/manage'
  const back = window.history.state?.back
  if (typeof back === 'string' && router.resolve(back).path === router.resolve(target).path) {
    router.back()
    return
  }
  router.replace(target)
}

onMounted(async () => {
  await $authReady
  const approvedId = String(route.query.approvedId || '')
  if (approvedId && manager.value) {
    listTab.value = 'approved'
    selectedLeague.value = route.query.league === 'LALIGA' ? 'LALIGA' : 'EPL'
  }
  await load()
  const requestId = String(route.query.requestId || '')
  if (requestId) {
    const item = items.value.find(row => row.id === requestId)
    if (item) open(item)
  } else if (approvedId && manager.value) {
    const item = items.value.find(row => row.id === approvedId && row.status === 'approved' && row.requestType !== 'NUMBER_CHANGE')
    if (item) {
      selectedLeague.value = item.payload.leagueId === 'LALIGA' ? 'LALIGA' : 'EPL'
      await nextTick()
      void toggleApprovedDetail(item)
      await nextTick()
      document.getElementById(`approved-detail-${item.id}`)?.scrollIntoView({ block: 'center' })
    }
  } else if (route.query.matchId) await startNew()
})
watch(() => route.query.requestId, async value => {
  const requestId = String(value || '')
  if (!requestId) return
  await load()
  const item = items.value.find(row => row.id === requestId)
  if (item) open(item)
})
</script>

<template>
  <main class="requestsPage">
    <header class="pageHero">
      <div class="heroCopy">
        <a class="backLink" :href="lobbyPath || '/manage'" @click.prevent="goBack">{{ lobbyPath ? '← 경기 대기방' : '← 데이터 관리' }}</a>
        <h1>선수 등록 요청</h1>
      </div>
      <div class="heroSide">
        <div class="pendingSummary"><span>검토 대기</span><strong>{{ pendingCount }}건</strong></div>
        <div class="newRequest" @keydown.esc="newMenuOpen = false"><button class="newRequestButton" :disabled="busy || loading" :aria-expanded="newMenuOpen" aria-controls="new-request-menu" @click="newMenuOpen = !newMenuOpen">＋ 새 요청 <span>⌄</span></button><div v-if="newMenuOpen" id="new-request-menu" class="newRequestMenu"><button @click="startNew('REGISTRATION')">새 선수 등록 요청</button><button @click="startNew('NUMBER_CHANGE')">등번호 변경 요청</button></div></div>
      </div>
    </header>
    <p v-if="error" class="error" role="alert">{{ error }}</p><p v-if="message" class="success" role="status">{{ message }}</p>
    <section v-if="editing" class="editor">
      <div class="sectionHead"><h2>{{ requestTitle }}<template v-if="active"> · {{ statuses[active.status] }} · {{ active.requestedName }}</template></h2><button type="button" :disabled="busy" @click="editing = false">닫기</button></div>
      <form @submit.prevent="manager && active ? review(reviewAction) : submit()">
        <PlayerRegistrationForm :key="`${active?.id || 'new'}-${requestType}`" v-model="form" :selection-only="isNumberChange" :disabled="busy || !editable" />
        <PlayerNumberChangeForm v-if="isNumberChange" :key="active?.id || 'new-number'" v-model="numberForm" :disabled="busy || !editable" />
        <p v-if="!isNumberChange && /^https?:\/\//i.test(form.sourceUrl)"><a :href="form.sourceUrl" target="_blank" rel="noopener noreferrer">참고 자료 열기 ↗</a></p>
        <template v-if="manager && active?.status === 'pending'">
          <div v-if="!isNumberChange" class="reviewBox">
            <label>기존 p_id로 확인 (선택)<input v-model.trim="duplicatePlayerId" :disabled="busy" maxlength="100" placeholder="기존 p_id를 알면 입력하세요"></label>
            <button type="button" :disabled="busy" @click="checkDuplicates">영문 FULLNAME · p_id 중복 확인</button>
            <p v-if="duplicateChecked && !duplicates.length">영문 FULLNAME이 일치하는 기존 선수가 없습니다.</p>
            <label v-if="duplicateChecked">등록 방식<select v-model="existingPlayerId"><option value="" :disabled="!!duplicates.length">{{ duplicates.length ? '기존 선수의 p_id를 선택하세요' : '새 선수로 등록' }}</option><option v-for="p in duplicates" :key="p.id" :value="p.id">p_id: {{ p.id }} · {{ p.nameFull }} · {{ p.name }} · {{ p.birth || '생년월일 없음' }}</option></select></label>
            <p v-if="existingPlayerId">기존 선수의 기본 정보는 유지하고, 필요한 팀 소속 정보를 연결합니다.</p>
          </div>
          <div class="actions"><button type="button" :disabled="busy" @click="deletePendingRequest">요청 삭제</button><button type="submit" :disabled="busy" @click="reviewAction = 'edit'">수정 저장</button><button class="primary" type="submit" :disabled="busy || (!isNumberChange && (!duplicateChecked || (!!duplicates.length && !existingPlayerId)))" @click="reviewAction = 'approve'">승인 · DB 반영</button></div>
        </template>
        <div v-else-if="editable" class="actions"><button class="primary" :disabled="busy" type="submit">{{ isNumberChange ? '등번호 변경 요청 제출' : '등록 요청 제출' }}</button></div>
      </form>
    </section>
    <section class="list">
      <div class="listIntro"><h2>요청 현황</h2><button class="refreshButton" :disabled="busy || loading" @click="load">↻ 목록 새로고침</button></div>
      <div class="viewSwitch" role="tablist" aria-label="요청 목록 보기 방식">
        <button role="tab" :aria-selected="listTab === 'requests'" :class="{ active: listTab === 'requests' }" @click="listTab = 'requests'">{{ manager ? '전체 등록 요청' : '내 등록 요청' }}</button>
        <button v-if="manager" role="tab" :aria-selected="listTab === 'approved'" :class="{ active: listTab === 'approved' }" @click="listTab = 'approved'">등록 완료 선수</button>
      </div>
      <div class="leagueSection">
        <div class="leagueSectionTitle"><span>리그 선택</span></div>
        <div class="leagueOptions" role="group" aria-label="리그 선택">
          <button v-for="league in leagues" :key="league.id" class="leagueOption" :class="{ active: selectedLeague === league.id }" :aria-pressed="selectedLeague === league.id" @click="selectedLeague = league.id"><span class="leagueName">{{ league.name }}</span><small>{{ leagueCounts[league.id] }}건</small></button>
        </div>
      </div>
      <div class="resultToolbar"><span>{{ selectedLeague === 'EPL' ? '프리미어리그' : '라리가' }} · {{ listTab === 'requests' ? visible.length : approvedByDate.reduce((count, group) => count + group.players.length, 0) }}건</span><select v-if="listTab === 'requests'" v-model="filter" aria-label="요청 처리 상태"><option value="">전체 상태</option><option v-for="(label, value) in statuses" :key="value" :value="value">{{ label }}</option></select></div>
      <p v-if="loading" class="empty">목록을 불러오는 중...</p>
      <template v-else-if="listTab === 'requests'">
        <p v-if="!visible.length" class="empty">이 리그에 해당하는 요청이 없습니다.</p>
        <div v-else class="requestCards"><button v-for="item in visible" :key="item.id" class="requestCard" :disabled="busy" @click="open(item)">
          <span class="requestSymbol" :class="{ numberChange: item.requestType === 'NUMBER_CHANGE' }">{{ item.requestType === 'NUMBER_CHANGE' ? '#' : '+' }}</span>
          <span class="requestCardBody"><span class="requestCardKicker">{{ requestLabel(item) }} · {{ item.teamName }}</span><strong>{{ playerLabel(item) }}</strong><span class="requestCardDetail">{{ requestDetail(item) }}</span><span class="requestCardMeta"><span>요청자: {{ item.requestedName || '정보 없음' }}</span><span>요청 일시: {{ formatDateTime(item.createdAt) }}</span></span></span>
          <span class="requestCardEnd"><span class="statusPill" :class="item.status">{{ statuses[item.status] }}</span><span class="rowArrow" aria-hidden="true">→</span></span>
        </button></div>
      </template>
      <template v-else-if="manager">
        <div class="excelToolbar"><div><strong>엑셀 정리</strong><span>{{ selectableApproved.length }}명 대기 · {{ excelSelection.length }}명 선택</span></div><button class="primary" :disabled="busy || !excelSelection.length" @click="completeExcel">선택한 선수 엑셀 완료</button></div>
        <p v-if="!approvedByDate.length" class="empty">이 리그에 등록 완료된 선수가 없습니다.</p>
        <section v-for="group in approvedByDate" :key="group.day" class="dateGroup">
          <div class="dateGroupHead"><h3>{{ group.day }}</h3><span>{{ group.players.length }}명 등록</span></div>
          <div class="approvedCards">
            <div v-for="item in group.players" :key="item.id" class="approvedEntry">
              <div class="approvedRow" :class="{ excelDone: item.excelCompletedAt, isSelected: excelSelection.includes(item.id), isExpanded: expandedApprovedId === item.id }">
                <label v-if="!item.excelCompletedAt" class="selectionControl"><input v-model="excelSelection" type="checkbox" :value="item.id" :disabled="busy" :aria-label="`${playerLabel(item)} 엑셀 정리 선택`"><span class="selectionBox" aria-hidden="true">✓</span></label>
                <span v-else class="doneMark" aria-label="엑셀 완료">✓</span>
                <button class="approvedPlayer" :disabled="busy" :aria-expanded="expandedApprovedId === item.id" :aria-controls="`approved-detail-${item.id}`" :aria-label="`${playerLabel(item)} 등록 정보 ${expandedApprovedId === item.id ? '접기' : '펼치기'}`" @click="toggleApprovedDetail(item)">
                  <span><strong>{{ playerLabel(item) }}</strong><small>p_id {{ item.playerId }} · {{ item.teamName }} · {{ item.payload.seasonId.slice(0, 4) }}/{{ item.payload.seasonId.slice(6) }}</small><small>요청자: {{ item.requestedName || '정보 없음' }} · 요청 일시: {{ formatDateTime(item.createdAt) }}</small></span>
                  <span class="approvedRowEnd"><span v-if="item.excelCompletedAt" class="excelDonePill">엑셀 완료</span><span v-else class="excelPendingPill">엑셀 대기</span><span class="rowArrow" aria-hidden="true">{{ expandedApprovedId === item.id ? '⌄' : '→' }}</span></span>
                </button>
              </div>
              <section v-if="expandedApprovedId === item.id && approvedDetail" :id="`approved-detail-${item.id}`" class="approvedDetail" :aria-label="`${playerLabel(item)} 등록 선수 정보`">
                <div class="approvedDetailHead">
                  <div><strong>{{ approvedDetail.name }} 등록 선수 정보</strong><span>p_id {{ approvedDetail.playerId }}</span></div>
                  <div class="approvedDetailActions">
                    <NuxtLink class="approvedManageLink" :to="{ path: '/manage/players', query: { playerId: item.playerId, returnRequestId: item.id, returnLeague: selectedLeague } }">선수 관리에서 열기 ↗</NuxtLink>
                    <button type="button" @click="closeApprovedDetail">접기</button>
                  </div>
                </div>
                <p v-if="approvedDetailLoading" class="approvedDetailNotice">선수 DB 정보를 불러오는 중입니다.</p>
                <template v-else>
                  <p v-if="approvedDetailError" class="approvedDetailError">DB 조회 실패: {{ approvedDetailError }} · 아래는 승인 요청 값입니다.</p>
                  <p v-else-if="approvedDetail.usingRequestValues" class="approvedDetailNotice">DB에서 확인되지 않은 항목은 승인 요청 값으로 표시합니다.</p>
                  <p v-if="approvedDetail.nameDiffers" class="approvedNameDifference">요청서 이름 <strong>{{ approvedDetail.requestName }}</strong> → 현재 선수 DB 이름 <strong>{{ approvedDetail.name }}</strong>. 아래 ‘이름’은 현재 DB 값입니다.</p>
                  <dl class="approvedDetailGrid">
                    <div><dt>p_id</dt><dd>{{ approvedDetail.playerId }}</dd></div>
                    <div><dt>이름</dt><dd>{{ approvedDetail.name }}</dd></div>
                    <div><dt>영문 약칭</dt><dd>{{ approvedDetail.nameEn }}</dd></div>
                    <div><dt>영문 전체 이름</dt><dd>{{ approvedDetail.nameFull }}</dd></div>
                    <div><dt>생년월일</dt><dd>{{ approvedDetail.birth }}</dd></div>
                    <div><dt>국적</dt><dd>{{ approvedDetail.nation }}</dd></div>
                    <div><dt>국가명(영문)</dt><dd>{{ approvedDetail.nationEn }}</dd></div>
                    <div><dt>FIFA 코드</dt><dd>{{ approvedDetail.nationCode }}</dd></div>
                    <div><dt>키</dt><dd>{{ approvedDetail.height }}</dd></div>
                    <div><dt>주발</dt><dd>{{ approvedDetail.foot }}</dd></div>
                    <div><dt>리그 · 시즌</dt><dd>{{ approvedDetail.league }} · {{ approvedDetail.season }}</dd></div>
                    <div><dt>소속팀</dt><dd>{{ approvedDetail.team }} <small>({{ approvedDetail.teamId }})</small></dd></div>
                    <div><dt>등번호 · 포지션</dt><dd>{{ approvedDetail.no }}번 · {{ approvedDetail.pos }}</dd></div>
                    <div><dt>소속 시작 · 종료</dt><dd>{{ approvedDetail.contractFrom }} ~ {{ approvedDetail.contractTo }}</dd></div>
                    <div><dt>등록 유형 · 요청 적용일</dt><dd>{{ approvedDetail.kind }} · {{ approvedDetail.requestFrom }}</dd></div>
                    <div v-if="approvedDetail.note" class="approvedDetailWide"><dt>추가 설명</dt><dd>{{ approvedDetail.note }}</dd></div>
                    <div v-if="approvedDetail.sourceUrl" class="approvedDetailWide"><dt>참고 링크</dt><dd><a v-if="/^https?:\/\//i.test(approvedDetail.sourceUrl)" :href="approvedDetail.sourceUrl" target="_blank" rel="noopener noreferrer">참고 자료 열기 ↗</a><span v-else>{{ approvedDetail.sourceUrl }}</span></dd></div>
                  </dl>
                </template>
              </section>
            </div>
          </div>
        </section>
      </template>
    </section>
  </main>
</template>

<style scoped>
.reviewBox input{font:inherit;background:#202d3d;color:#edf3f9;border:1px solid #41516a;border-radius:6px;padding:9px 13px}.reviewBox>button{margin-top:12px}
.newRequest{position:relative;flex-shrink:0}.newRequestMenu{position:absolute;right:0;top:calc(100% + 6px);z-index:10;width:210px;padding:6px;background:#19222e;border:1px solid #41516a;border-radius:8px}.newRequestMenu button{display:block;width:100%;text-align:left;border:0;background:transparent}.newRequestMenu button:hover{background:#26374b}.requestRow .requestKind{display:inline-block;color:#7ed1df;margin:0 0 8px;border:1px solid #41516a;border-radius:4px;padding:3px 7px}
.requestsPage{box-sizing:border-box;height:800px;overflow-y:auto;background:#111820;color:#edf3f9;padding:28px;max-width:1280px;margin:auto;font-family:inherit}header,.sectionHead,.actions,.filters{display:flex;align-items:center;justify-content:space-between;gap:12px}header{align-items:flex-start}h1{font-size:24px;margin:12px 0}h2{font-size:17px}p{line-height:1.6;color:#a9b9cb}a{color:#76d4e6}button,select,textarea{font:inherit;background:#202d3d;color:#edf3f9;border:1px solid #41516a;border-radius:6px;padding:9px 13px}button{cursor:pointer}button:disabled{opacity:.5;cursor:default}.editor,.list{background:#19222e;border:1px solid #304052;border-radius:10px;padding:20px;margin-top:20px}.sectionHead{margin-bottom:16px}.actions{justify-content:flex-end;margin-top:18px}.primary{background:#167185;border-color:#48bbd2;font-weight:700}.error{color:#ffc4b9;background:#482c30;padding:12px}.success{color:#a5edc9;background:#163c33;padding:12px}.notice{color:#ffe0a4}.reviewBox{margin-top:16px;padding:16px;background:#111820;border-radius:8px}.reviewBox label{display:flex;flex-direction:column;gap:8px;margin-top:14px}.reviewBox textarea{box-sizing:border-box;width:100%}.requestRow{display:flex;justify-content:space-between;align-items:center;text-align:left;width:100%;margin-top:10px;padding:15px;gap:16px}.requestRow small{display:block;color:#b0bed0;margin-top:6px}.badge{white-space:nowrap;font-size:12px;color:#b6d6ff}.approved{color:#9ce7c4}.empty{padding:20px;text-align:center}@media(max-width:650px){.requestsPage{padding:16px}header,.sectionHead{align-items:stretch;flex-direction:column}.filters{flex-wrap:wrap}.requestRow{align-items:flex-start}.editor,.list{padding:14px}}
.tabs{display:flex;gap:8px;flex-wrap:wrap}.tabs button.selected{background:#167185;border-color:#48bbd2;font-weight:700}.leagueTabs{margin:10px 0 18px}.dateGroup{border-top:1px solid #304052;padding-top:8px;margin-top:18px}.dateGroup h3{font-size:15px;color:#d5e4f5}
.excelActions,.approvedRow{display:flex;align-items:center;gap:12px}.excelActions{justify-content:space-between;color:#a9b9cb}.approvedRow input{width:18px;height:18px;flex-shrink:0}.approvedRow .requestRow{margin-top:8px}.excelDone{opacity:.45}.doneMark{width:18px;text-align:center;color:#9ce7c4}
.pageHero{position:relative;display:flex;align-items:flex-end;gap:28px;min-height:170px;padding:20px 26px;border:1px solid #315163;border-radius:16px;background:radial-gradient(circle at 76% 18%,#20505c72,transparent 40%),linear-gradient(125deg,#172c3b,#111d29 65%);overflow:visible}
.pageHero::after{content:"";position:absolute;left:30px;bottom:0;width:90px;height:3px;background:#e3af36;border-radius:3px}
.heroCopy{position:relative;z-index:1}.heroCopy .backLink{display:inline-block;margin-bottom:22px;color:#9bbed0;text-decoration:none}.heroCopy .backLink:hover{color:#f7db91}.eyebrow{display:block;color:#71c6d4;font-size:11px;font-weight:800;letter-spacing:.16em}.heroCopy h1{font-size:32px;line-height:1.16;letter-spacing:-.04em;margin:9px 0 10px}.heroCopy p{margin:0;color:#b6c8d6;font-size:14px}.heroSide{position:relative;z-index:2;display:flex;align-items:center;gap:12px;flex-shrink:0;margin-left:auto;padding-bottom:4px}.pendingSummary{display:flex;align-items:center;gap:8px;padding:11px 14px;border:1px solid #4a6470;border-radius:9px;background:#10222bc9;color:#cbdce2;font-size:13px}.pendingSummary strong{color:#f4c45b;font-size:15px}.summaryPulse{width:7px;height:7px;border-radius:50%;background:#efb63a;box-shadow:0 0 0 4px #efb63a24}.newRequestButton{border-color:#e7b343;background:#e7b343;color:#101923;font-weight:800;box-shadow:0 5px 20px #e7b34325}.newRequestButton:hover:not(:disabled){background:#f2c65e}.newRequestButton span{margin-left:7px}.newRequestMenu{box-shadow:0 14px 35px #0007}
.list{margin-top:16px;padding:0;overflow:hidden;background:#17212d;border-color:#344757;border-radius:14px;box-shadow:0 16px 48px #050b1229}.listIntro{display:flex;align-items:center;justify-content:space-between;gap:18px;padding:18px 24px 14px}.listIntro h2{margin:5px 0 2px;font-size:22px;letter-spacing:-.03em}.listIntro p{margin:0;font-size:13px}.refreshButton{border-color:#485d70;background:#203143;color:#d8e4ed;font-size:13px}.refreshButton:hover:not(:disabled){border-color:#78bfd0;color:white}
.viewSwitch{display:flex;gap:4px;margin:0 24px 0;padding:4px;background:#101923;border:1px solid #2c3c4b;border-radius:10px}.viewSwitch button{flex:1;border:0;background:transparent;color:#aabccc;font-size:14px;font-weight:700;padding:12px 18px}.viewSwitch button.active{background:#284657;color:#f6fbff;box-shadow:inset 0 0 0 1px #5aa9ba,0 4px 12px #0004}.viewSwitch button:not(.active):hover{color:#fff;background:#1d2b39}
.leagueSection{padding:14px 24px 16px;border-bottom:1px solid #304251}.leagueSectionTitle{display:flex;align-items:baseline;gap:12px;margin-bottom:12px}.leagueSectionTitle>span{font-size:13px;font-weight:800;color:#d6e4ee}.leagueSectionTitle small{font-size:12px;color:#8499a9}.leagueOptions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.leagueOption{display:flex;align-items:center;gap:11px;min-width:0;padding:13px 14px;text-align:left;border:1px solid #3c5061;border-radius:10px;background:#1c2a38;color:#c9d8e2}.leagueOption:hover:not(:disabled){border-color:#7ac0ce;background:#24384a}.leagueOption.active{border-color:#60bfd1;background:linear-gradient(105deg,#1c4955,#203447);box-shadow:inset 0 0 0 1px #60bfd155}.leagueMonogram{display:grid;place-items:center;width:34px;height:34px;flex-shrink:0;border-radius:8px;background:#324c60;color:#e8f5fa;font-size:11px;font-weight:900;letter-spacing:.04em}.leagueOption.active .leagueMonogram{background:#73cad9;color:#11232b}.leagueName{font-weight:800;font-size:14px}.leagueOption small{margin-left:auto;color:#9fb7c5;font-size:12px;white-space:nowrap}.leagueOption.active small{color:#d5f1f5}
.resultToolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 24px 8px;color:#9eb5c5;font-size:12px;font-weight:700}.resultToolbar select{padding:7px 11px;font-size:12px;background:#1e2b39}.requestCards{display:grid;gap:10px;padding:5px 24px 24px}.requestCard{display:flex;align-items:center;gap:14px;width:100%;margin:0;padding:16px;border-radius:11px;border:1px solid #374b5b;background:#1e2b39;text-align:left;transition:border-color .15s,background .15s,transform .15s}.requestCard:hover:not(:disabled){border-color:#75bdcc;background:#25384a;transform:translateY(-1px)}.requestSymbol{display:grid;place-items:center;width:42px;height:42px;flex-shrink:0;border-radius:11px;background:#204654;color:#8ee0e9;font-size:24px;font-weight:700}.requestSymbol.numberChange{background:#4b3b29;color:#f4ca7a;font-size:18px}.requestCardBody{display:flex;flex-direction:column;min-width:0;flex:1}.requestCardKicker{color:#8db3c2;font-size:11px;font-weight:700}.requestCardBody strong{margin-top:3px;font-size:17px;color:#f1f7fb}.requestCardDetail{margin-top:4px;font-size:12px;color:#becbd6;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.requestCardMeta{display:flex;flex-wrap:wrap;gap:4px 16px;margin-top:11px;padding-top:10px;border-top:1px solid #344757;color:#96acbc;font-size:11px}.requestCardEnd{display:flex;align-items:center;gap:14px;align-self:stretch}.statusPill{align-self:flex-start;padding:5px 9px;border:1px solid #a57b3b;border-radius:99px;background:#493822;color:#f1c676;font-size:11px;font-weight:800;white-space:nowrap}.statusPill.approved{border-color:#478c73;background:#1d3f38;color:#a6e1c3}.rowArrow{align-self:center;color:#86a8b8;font-size:21px}
.excelToolbar{display:flex;align-items:center;justify-content:space-between;gap:16px;margin:6px 24px 18px;padding:14px 16px;border:1px solid #3f5c65;border-radius:10px;background:#1b353d}.excelToolbar>div{display:flex;align-items:center;gap:10px}.excelToolbar strong{color:#d9f3ef;font-size:13px}.excelToolbar span{color:#a9c9c7;font-size:12px}.excelToolbar button{font-size:12px}.dateGroup{margin:0 24px 20px;padding:0;border:0}.dateGroupHead{display:flex;align-items:center;gap:10px;margin:0 0 10px}.dateGroupHead h3{margin:0;color:#dcebf2;font-size:14px}.dateGroupHead span{padding:3px 8px;border-radius:99px;background:#304052;color:#b4c6d5;font-size:11px}.approvedCards{display:grid;gap:8px}.approvedRow{display:flex;align-items:center;gap:12px;padding:11px 13px;border:1px solid #384d5e;border-radius:10px;background:#202e3d;opacity:1}.approvedRow.isSelected{border-color:#74c7d5;background:#223d48}.approvedRow.excelDone{border-color:#2e404d;background:#18242f}.selectionControl{position:relative;display:grid;place-items:center;width:24px;height:24px;flex-shrink:0;cursor:pointer}.selectionControl input{position:absolute;width:1px;height:1px;opacity:0}.selectionBox,.doneMark{display:grid;place-items:center;width:21px;height:21px;box-sizing:border-box;border:1.5px solid #738da0;border-radius:5px;color:transparent;font-size:14px;font-weight:800}.selectionControl input:checked+.selectionBox{background:#70c8d5;border-color:#70c8d5;color:#10232a}.selectionControl input:focus-visible+.selectionBox{outline:2px solid #f0c565;outline-offset:3px}.doneMark{border-color:#376857;background:#20473b;color:#b0e6c7}.approvedPlayer{display:flex;align-items:center;justify-content:space-between;gap:14px;flex:1;min-width:0;padding:0;border:0;background:none;text-align:left}.approvedPlayer:hover:not(:disabled){background:none}.approvedPlayer>span:first-child{display:flex;flex-direction:column;gap:4px;min-width:0}.approvedPlayer strong{font-size:15px;color:#edf4fa}.approvedPlayer small{color:#a7b9c8;font-size:11px}.approvedRowEnd{display:flex;align-items:center;gap:14px;white-space:nowrap}.excelDonePill,.excelPendingPill{font-size:11px;font-weight:800}.excelDonePill{color:#8bbda8}.excelPendingPill{color:#e7c27e}.empty{margin:5px 24px 24px;padding:35px 20px;border:1px dashed #3d5262;border-radius:10px;background:#192532;color:#9fb4c2;text-align:center}
.leagueOptions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.leagueOption{flex:0 1 auto;min-width:170px;max-width:220px;padding:8px 11px;gap:8px;border-radius:8px}
.leagueMonogram{width:27px;height:27px;border-radius:6px;font-size:10px}
.leagueName{font-size:13px}
.leagueOption small{margin-left:10px}
.requestsPage{background:#101a27;color:#edf0f3}
.requestsPage a{color:#d5b87a}
button,select,textarea{border-color:#3c5064;background:#233448;color:#edf0f3}
.editor{border-color:#35495c;background:#1a293a}
.reviewBox{background:#132131}
.reviewBox input{border-color:#3c5064;background:#233448;color:#edf0f3}
.pageHero{align-items:center;min-height:0;padding:22px 26px;border-color:#3a5063;border-radius:10px;background:#1c2c3d}
.pageHero::after{display:none}
.heroCopy .backLink{margin-bottom:12px;color:#a9bbc9}
.heroCopy .backLink:hover{color:#edf0f3}
.heroCopy h1{margin:0;font-size:28px}
.pendingSummary{border-color:#526173;background:#223448;color:#b9c8d5}
.pendingSummary strong{color:#e5bd6f}
.newRequestButton{border-color:#d5a849;background:#d5a849;color:#1d2630;box-shadow:none}
.newRequestButton:hover:not(:disabled){border-color:#e4bb64;background:#e4bb64}
.newRequestMenu{border-color:#3c5064;background:#233448}
.list{border-color:#35495c;border-radius:10px;background:#192839;box-shadow:none}
.listIntro h2{margin:0;font-size:19px;color:#edf0f3}
.refreshButton{border-color:#465b70;background:#27394d;color:#c9d7e2}
.refreshButton:hover:not(:disabled){border-color:#8297a8;color:#fff}
.viewSwitch{border-color:#34495d;background:#122030}
.viewSwitch button{color:#b4c2ce}
.viewSwitch button.active{background:#30465e;color:#f6f7f8;box-shadow:inset 0 0 0 1px #6d8192}
.viewSwitch button:not(.active):hover{background:#25384c}
.leagueSection{border-bottom-color:#35495c}
.leagueSectionTitle>span{color:#b8c7d3}
.leagueOption{border-color:#41566a;background:#23364a;color:#d9e1e8}
.leagueOption:hover:not(:disabled){border-color:#8295a5;background:#2c4258}
.leagueOption.active{border-color:#b79658;background:#344458;box-shadow:none}
.leagueOption small,.leagueOption.active small{color:#bdcbd7}
.resultToolbar{color:#b1c2d0}
.resultToolbar select{border-color:#465b70;background:#27394d}
.requestCard{border-color:#3b5064;background:#223448}
.requestCard:hover:not(:disabled){border-color:#8299aa;background:#2a3e54}
.requestSymbol{background:#354a60;color:#dbe6ee}
.requestSymbol.numberChange{background:#4b3d30;color:#e2bf7e}
.requestCardKicker,.requestCardMeta{color:#b1c2d0}
.requestCardMeta{border-top-color:#40546a}
.statusPill{border-color:#8a6e3e;background:#493c2b;color:#e8ca8d}
.statusPill.approved{border-color:#55745f;background:#2c453a;color:#c0dcc6}
.rowArrow{color:#a9bdcc}
.excelToolbar{border-color:#43586b;background:#24394c}
.excelToolbar strong{color:#e7edf1}
.excelToolbar span{color:#becbd5}
.primary{border-color:#ad853e;background:#ad853e;color:#fff}
.primary:hover:not(:disabled){border-color:#c0974f;background:#c0974f}
.dateGroupHead h3{color:#e4ebf0}
.dateGroupHead span{background:#31465b;color:#c4d2de}
.approvedRow{border-color:#3b5064;background:#23364a}
.approvedRow.isSelected{border-color:#bd9a57;background:#304255}
.approvedRow.excelDone{border-color:#35495c;background:#1e2e3e}
.approvedRow.isExpanded{border-color:#708da2;border-radius:10px 10px 0 0}
.approvedRow.excelDone.isExpanded{opacity:1}
.approvedDetail{padding:17px 20px 19px 49px;border:1px solid #708da2;border-top:0;border-radius:0 0 10px 10px;background:#1a2939}
.approvedDetailHead{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}
.approvedDetailHead>div:first-child{display:flex;align-items:baseline;flex-wrap:wrap;gap:8px 14px}
.approvedDetailHead strong{font-size:15px;color:#edf3f7}
.approvedDetailHead span{font-size:12px;color:#9fb6c7}
.approvedDetailHead button{padding:5px 10px;font-size:12px}
.approvedDetailHead .approvedDetailActions{display:flex;align-items:center;gap:8px}
.approvedDetailHead .approvedManageLink{display:inline-flex;align-items:center;padding:6px 10px;border:1px solid #647f95;border-radius:6px;background:#263b50;color:#d8e9f5;text-decoration:none;font-size:12px;font-weight:700}
.approvedDetailHead .approvedManageLink:hover{border-color:#9cb7ca;background:#304a62}
.approvedDetailNotice,.approvedDetailError{margin:11px 0 0;font-size:12px}
.approvedDetailError{color:#ffc4b9}
.approvedNameDifference{margin:12px 0 0;padding:8px 11px;border:1px solid #7c6745;border-radius:6px;background:#3a3227;color:#eed9af;font-size:12px}
.approvedNameDifference strong{color:#fff0ce}
.approvedDetailGrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:15px 18px;margin:17px 0 0}
.approvedDetailGrid>div{min-width:0}
.approvedDetailGrid dt{margin-bottom:5px;color:#93a9ba;font-size:11px;font-weight:700}
.approvedDetailGrid dd{margin:0;color:#edf3f7;font-size:13px;font-weight:650;overflow-wrap:anywhere}
.approvedDetailGrid dd small{color:#a8bdcb;font-size:11px}
.approvedDetailGrid .approvedDetailWide{grid-column:1/-1}
.approvedDetailGrid .approvedDetailWide dd{white-space:pre-wrap}
.selectionControl input:checked+.selectionBox{border-color:#d1aa61;background:#d1aa61;color:#1b2733}
.excelDonePill{color:#a5c7aa}
.excelPendingPill{color:#e5bd79}
.empty{border-color:#465b70;background:#1d2f41;color:#b1c2d0}
@media(max-width:750px){.pageHero{align-items:stretch;flex-direction:column;min-height:0}.heroSide{margin-left:0}.listIntro{align-items:flex-start;flex-direction:column}.refreshButton{align-self:flex-end}.requestCard{align-items:flex-start}.requestCardEnd{flex-direction:column;gap:6px}.approvedPlayer{align-items:flex-start;flex-direction:column}.approvedRowEnd{align-self:flex-end}.excelToolbar{align-items:flex-start;flex-direction:column}.leagueSectionTitle{flex-direction:column;gap:2px}.approvedDetail{padding:16px}.approvedDetailGrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:480px){.approvedDetailGrid{grid-template-columns:1fr}}
</style>
