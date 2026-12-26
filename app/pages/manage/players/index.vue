<script setup lang="ts">
// 선수 관리 — 리그/시즌/팀 필터로 좁힌 선수 목록을 한 표에 보여주고, 신원 수정 +
// 이적 이력(계약) 조회·추가를 지원한다. "전체 선수"가 이미 Firestore에 다 들어가 있어서
// (해외/타 리그 포함) 팀 필터 없이 리그+시즌만으로도 조회되지만, 그 리그 소속 팀들의
// 계약만 모아서 찾는 방식이라 결과는 항상 그 리그로 좁혀진다.

import { collection, doc, getDocs, setDoc, Timestamp, writeBatch, type Firestore } from 'firebase/firestore'
import type { LeagueDoc, PlayerDoc, TeamDoc } from '~/types/schema'
import { canAccessManagement } from '~/utils/managementAccess'
import { isTransferClubTeam } from '~/utils/transferTeamOptions'
import {
  comparePlayerIds, fetchPlayerProfiles, fetchPlayerContracts, fetchPlayersByTeamsAndSeason, todayLabel, transferPlayer, retirePlayer, departToOtherLeague,
  updatePlayerContract, deletePlayerContract, type PlayerContract, type PlayerRow,
} from '~/utils/playerContracts'

// "이적할 팀" 드롭다운의 특수 옵션(선수 추가 쪽 팀 선택엔 안 씀 — 신규 등록은 항상 실제
// 소속팀이 있어야 하니까). 우리가 안 쫓는 팀/리그로 나가는 경우에만 고른다.
const OTHER_LEAGUE = '__OTHER_LEAGUE__'

const { $db, $auth } = useNuxtApp()
const route = useRoute()
const returnRequestId = computed(() => {
  const value = route.query.returnRequestId
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,100}$/.test(value) ? value : ''
})
const returnLeague = computed(() => route.query.returnLeague === 'LALIGA' ? 'LALIGA' : 'EPL')
const manager = computed(() => canAccessManagement($auth.currentUser?.email))
const { request: backendRequest } = useBackendApi()
let newPlayerRequestId = ''
const db = $db as Firestore

async function invalidatePlayerRosters(teamIds: string[]) {
  const unique = [...new Set(teamIds.filter(Boolean))]
  if (!unique.length) return
  await backendRequest('/api/v1/player-requests/roster-version', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ teamIds: unique }),
  })
}

type TeamRow = TeamDoc & { id: string }

const LEAGUES = [
  { id: 'EPL', label: '프리미어리그' },
  { id: 'LALIGA', label: '라리가' },
]
const seasons = ['2026/27', '2025/26', '2024/25', '2023/24', '2022/23', '2021/22', '2020/21']

const teams = ref<TeamRow[]>([])
const competitionTypes = ref<Map<string, NonNullable<PlayerContract['competitionType']>>>(new Map())
const selectedLeague = ref('EPL')
const selectedSeason = ref(seasons[0])
const selectedTeamFilter = ref('') // '' = 전체
const tableSort = ref<'id' | 'position' | 'number'>('id')
const tableSortDirection = ref<'asc' | 'desc'>('asc')

const rows = ref<{ player: PlayerRow; contracts: PlayerContract[] }[]>([])
const loading = ref(true)
const loadError = ref('')
const deleteTarget = ref<PlayerRow | null>(null)
const deleteName = ref('')
const deletingPlayer = ref(false)
const deleteError = ref('')
const nameSearch = ref('')
const pageSize = 50
const currentPage = ref(1)
const profileLoading = ref(false)
const profileCache = new Map<string, PlayerRow>()
let listRequestId = 0
let profileRequestId = 0

// 선수명 검색은 리그/시즌/팀 필터를 무시하고 전체 players 컬렉션을 직접 뒤진다 —
// "전체 선수 다 들어가 있다"는 그 방대한 데이터를 시즌 필터 없이도 찾을 수 있어야 해서다.
// 계약을 안 갖고 오므로(contracts:[]) 표시는 PlayerDoc에 캐시된 currentTeamId 등을 쓴다.
const searchResults = ref<PlayerRow[]>([])
const searching = ref(false)
let allPlayersCache: PlayerRow[] | null = null
let allPlayersRequest: Promise<PlayerRow[]> | null = null
let searchRequestId = 0
let searchTimer: ReturnType<typeof setTimeout> | undefined
watch(nameSearch, q => {
  clearTimeout(searchTimer)
  const trimmed = q.trim()
  if (!trimmed) { searchResults.value = []; return }
  searchTimer = setTimeout(() => runNameSearch(trimmed), 300)
})
function normalizePlayerSearch(value: string): string {
  return value
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .normalize('NFC')
    .toLowerCase()
    .replace(/[^a-z0-9가-힣]/g, '')
}

async function loadAllPlayersForSearch(force = false): Promise<PlayerRow[]> {
  if (!force && allPlayersCache) return allPlayersCache
  if (!force && allPlayersRequest) return allPlayersRequest
  allPlayersRequest = getDocs(collection(db, 'players')).then(snap =>
    snap.docs.map(item => ({ ...(item.data() as PlayerDoc), id: item.id })),
  )
  try {
    allPlayersCache = await allPlayersRequest
    return allPlayersCache
  } finally {
    allPlayersRequest = null
  }
}

// 전체 선수 목록을 한 번 캐시한 뒤 모든 이름 필드와 생년월일을 부분 검색한다.
// Firestore prefix query와 달리 Fernandes처럼 정식 영문명 중간 단어도 찾을 수 있다.
async function runNameSearch(q: string) {
  const requestId = ++searchRequestId
  searching.value = true
  try {
    const term = normalizePlayerSearch(q)
    // Numeric p_id searches need one document, not the full name-search cache.
    const players = /^\d{10}$/.test(q)
      ? await fetchPlayerProfiles(db, [q])
      : await loadAllPlayersForSearch()
    if (requestId !== searchRequestId) return
    searchResults.value = players
      .filter(player => [player.id, player.name, player.nameEn, player.nameFull, player.birth]
        .some(value => value && normalizePlayerSearch(String(value)).includes(term)))
      .sort((a, b) => comparePlayerIds(a.id, b.id))
      .slice(0, 100)
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === searchRequestId) searching.value = false
  }
}

function buildPlayerSearchTerms(values: { name?: string | null; nameEn?: string | null; nameFull?: string | null; birth?: string | null }): string[] {
  const terms = new Set<string>()
  for (const source of [values.name, values.nameEn, values.nameFull]) {
    if (!source) continue
    const parts = [source, ...source.split(/[\s.,()\-_/]+/)]
    for (const part of parts) {
      const normalized = normalizePlayerSearch(part)
      if (!normalized) continue
      for (let length = Math.min(2, normalized.length); length <= normalized.length; length += 1) {
        terms.add(normalized.slice(0, length))
      }
    }
  }
  const birthKey = normalizePlayerSearch(values.birth ?? '')
  if (birthKey) {
    for (let length = Math.min(4, birthKey.length); length <= birthKey.length; length += 1) terms.add(birthKey.slice(0, length))
  }
  return [...terms]
}

const leagueTeams = computed(() => teams.value.filter(t => t.currentLeagueId === selectedLeague.value))
const transferTeams = computed(() => teams.value.filter(team => isTransferClubTeam(team, competitionTypes.value)))

function shirtNumber(r: { player: PlayerRow; contracts: PlayerContract[] }): number | null {
  const value = Number.parseInt(String(contractForFilter(r)?.no ?? ''), 10)
  return Number.isFinite(value) ? value : null
}

function sortTableRows(list: { player: PlayerRow; contracts: PlayerContract[] }[]) {
  return [...list].sort((a, b) => {
    let order = 0
    if (tableSort.value === 'id') {
      order = comparePlayerIds(a.player.id, b.player.id)
    } else if (tableSort.value === 'position') {
      const positionOrder: Record<string, number> = { GK: 0, DF: 1, MF: 2, FW: 3 }
      const aPosition = positionOrder[String(contractForFilter(a)?.pos ?? '').toUpperCase()]
      const bPosition = positionOrder[String(contractForFilter(b)?.pos ?? '').toUpperCase()]
      if (aPosition == null && bPosition != null) return 1
      if (aPosition != null && bPosition == null) return -1
      order = (aPosition ?? 0) - (bPosition ?? 0)
    } else {
      const aNumber = shirtNumber(a)
      const bNumber = shirtNumber(b)
      if (aNumber == null && bNumber != null) return 1
      if (aNumber != null && bNumber == null) return -1
      order = (aNumber ?? 0) - (bNumber ?? 0)
    }
    if (order !== 0) return tableSortDirection.value === 'asc' ? order : -order
    return comparePlayerIds(a.player.id, b.player.id)
  })
}

function toggleTableSort(field: 'id' | 'position' | 'number') {
  if (tableSort.value === field) tableSortDirection.value = tableSortDirection.value === 'asc' ? 'desc' : 'asc'
  else {
    tableSort.value = field
    tableSortDirection.value = 'asc'
  }
}

function tableSortIndicator(field: 'id' | 'position' | 'number') {
  if (tableSort.value !== field) return '↕'
  return tableSortDirection.value === 'asc' ? '▲' : '▼'
}

const filteredRows = computed(() => {
  if (nameSearch.value.trim()) {
    return sortTableRows(searchResults.value.map(p => ({ player: p, contracts: [] as PlayerContract[] })))
  }
  return sortTableRows(rows.value)
})

const pageCount = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize)))
const pagedRows = computed(() => filteredRows.value.slice((currentPage.value - 1) * pageSize, currentPage.value * pageSize))
watch([selectedLeague, selectedSeason, selectedTeamFilter, nameSearch, tableSort, tableSortDirection], () => { currentPage.value = 1 })
watch(pageCount, pages => { currentPage.value = Math.min(currentPage.value, pages) })
watch(() => `${loading.value}:${listRequestId}:${nameSearch.value.trim()}:${pagedRows.value.map(row => row.player.id).join(',')}`, () => { void loadVisibleProfiles() }, { flush: 'post' })

async function loadVisibleProfiles() {
  const requestId = ++profileRequestId
  const listVersion = listRequestId
  if (loading.value || nameSearch.value.trim()) { profileLoading.value = false; return }
  const ids = pagedRows.value.map(row => row.player.id).filter(id => !profileCache.has(id))
  profileLoading.value = true
  try {
    const players = await fetchPlayerProfiles(db, ids)
    if (requestId !== profileRequestId || listVersion !== listRequestId) return
    for (const player of players) profileCache.set(player.id, player)
    const missing = new Set(ids.filter(id => !profileCache.has(id)))
    rows.value = rows.value.filter(row => !missing.has(row.player.id)).map(row => ({
      ...row, player: profileCache.get(row.player.id) ?? row.player,
    }))
  } catch (e) {
    if (requestId === profileRequestId) loadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === profileRequestId) profileLoading.value = false
  }
}

function teamLabel(id: string) {
  const t = teams.value.find(t => t.id === id)
  return t ? (t.nameKr || t.name) : id
}
function contractType(contract: PlayerContract): NonNullable<PlayerContract['competitionType']> {
  return contract.competitionType ?? competitionTypes.value.get(contract.leagueId ?? '') ?? 'league'
}
function currentClubContract(contracts: PlayerContract[]) {
  return contracts.find(contract => contract.to === null && contractType(contract) !== 'national')
}
// 필터로 보고 있는 시즌 기준 "그 팀 계약"을 그 선수의 계약 목록에서 골라 표시용으로 쓴다 —
// 이적 이력이 있으면 한 선수가 여러 계약을 가질 수 있어서, 지금 필터에 맞는 것 하나를 고른다.
// 검색 결과(contracts가 비어있음)는 계약 대신 PlayerDoc의 currentTeamId 등 캐시를 쓴다.
function contractForFilter(r: { player: PlayerRow; contracts: PlayerContract[] }) {
  if (!r.contracts.length) {
    return r.player.currentTeamId ? { teamId: r.player.currentTeamId, no: r.player.currentNo, pos: r.player.currentPos } : undefined
  }
  if (selectedTeamFilter.value) return r.contracts.find(c => c.teamId === selectedTeamFilter.value) ?? r.contracts[0]
  return currentClubContract(r.contracts) ?? r.contracts[0]
}

async function loadPlayers() {
  const requestId = ++listRequestId
  profileRequestId++
  profileCache.clear()
  profileLoading.value = false
  loading.value = true
  loadError.value = ''
  try {
    const teamIds = selectedTeamFilter.value ? [selectedTeamFilter.value] : leagueTeams.value.map(t => t.id)
    const result = await fetchPlayersByTeamsAndSeason(db, teamIds, selectedSeason.value, { deferProfiles: true })
    if (requestId !== listRequestId) return
    rows.value = result
  } catch (e) {
    if (requestId === listRequestId) loadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === listRequestId) loading.value = false
  }
}

async function confirmDeletePlayer() {
  const target = deleteTarget.value
  if (!target || deleteName.value !== target.name || !manager.value) return
  deletingPlayer.value = true; deleteError.value = ''
  try {
    await backendRequest(`/api/v1/player-requests/players/${encodeURIComponent(target.id)}`, {
      method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: deleteName.value }),
    })
    deleteTarget.value = null; deleteName.value = ''; allPlayersCache = null
    closeDetail(); await loadPlayers()
    if (nameSearch.value.trim()) await runNameSearch(nameSearch.value.trim())
  } catch (e) { deleteError.value = e instanceof Error ? e.message : '선수를 삭제하지 못했습니다.' }
  finally { deletingPlayer.value = false }
}

onMounted(async () => {
  try {
    const [teamsSnap, leaguesSnap] = await Promise.all([
      getDocs(collection(db, 'teams')),
      getDocs(collection(db, 'leagues')),
    ])
    teams.value = teamsSnap.docs.map(d => ({ id: d.id, ...(d.data() as TeamDoc) }))
    const nextCompetitionTypes = new Map<string, NonNullable<PlayerContract['competitionType']>>()
    for (const item of leaguesSnap.docs) {
      const league = item.data() as LeagueDoc
      if (league.competitionType) nextCompetitionTypes.set(item.id, league.competitionType)
    }
    competitionTypes.value = nextCompetitionTypes
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e)
  }
  await loadPlayers()
  const playerId = String(route.query.playerId || '')
  if (/^\d{10}$/.test(playerId)) {
    loadError.value = ''
    nameSearch.value = playerId
    await nextTick()
    clearTimeout(searchTimer)
    await runNameSearch(playerId)
    const player = filteredRows.value.find(row => row.player.id === playerId)
    if (player) {
      await toggleDetail(player)
      await nextTick()
      document.getElementById(`player-detail-${playerId}`)?.scrollIntoView({ block: 'center' })
    } else if (!loadError.value) loadError.value = `p_id ${playerId} 선수를 찾을 수 없습니다.`
  }
})
watch([selectedLeague, selectedSeason, selectedTeamFilter], () => { closeDetail(); loadPlayers() })
// 리그를 바꾸면 그 리그에 없는 팀이 필터에 남아있을 수 있으니 초기화한다.
watch(selectedLeague, () => { selectedTeamFilter.value = '' })

// ---- 상세(행 클릭) ----
const selectedPlayerId = ref<string | null>(null)
const isEditingDetail = ref(false)
const editFields = ref({ name: '', nameEn: '', nameFull: '', birth: '', height: '', foot: '' as '' | 'L' | 'R' | 'B', nation: '', pos: '' })
const savingPlayer = ref(false)
const detailContracts = ref<PlayerContract[]>([])
const detailError = ref('')
const contractGroups = computed(() => [
  { type: 'league' as const, label: '리그 소속/계약 이력' },
  { type: 'national' as const, label: '국가대표 이력' },
  { type: 'cup' as const, label: '컵 대회 이력' },
].map(group => ({
  ...group,
  contracts: detailContracts.value.filter(contract => contractType(contract) === group.type),
})).filter(group => group.contracts.length > 0))

function selectedRow() {
  return filteredRows.value.find(r => r.player.id === selectedPlayerId.value) ?? null
}

function formatEnglishShortName(value: string) {
  return value.trim().replace(/^([A-Za-z])\.\s*(?=\S)/, '$1. ')
}

function setEditFieldsFromRow(r: { player: PlayerRow }) {
  editFields.value = {
    name: r.player.name ?? '', nameEn: formatEnglishShortName(r.player.nameEn ?? ''), nameFull: r.player.nameFull ?? '',
    birth: r.player.birth ?? '', height: r.player.height != null ? String(r.player.height) : '',
    foot: (r.player.foot as '' | 'L' | 'R' | 'B') ?? '', nation: r.player.nation ?? '',
    pos: r.player.currentPos ?? '',
  }
}

async function toggleDetail(r: { player: PlayerRow; contracts: PlayerContract[] }) {
  if (loading.value || (!nameSearch.value.trim() && profileLoading.value) || !r.player.name) return
  if (selectedPlayerId.value === r.player.id) { closeDetail(); return }
  isEditingDetail.value = false
  transferOpen.value = false
  editingContractId.value = null
  detailError.value = ''
  selectedPlayerId.value = r.player.id
  setEditFieldsFromRow(r)
  detailContracts.value = []
  await loadDetailContracts()
}
function closeDetail() {
  selectedPlayerId.value = null
  isEditingDetail.value = false
  transferOpen.value = false
  editingContractId.value = null
  detailError.value = ''
}

async function loadDetailContracts() {
  if (!selectedPlayerId.value) return
  try {
    detailContracts.value = await fetchPlayerContracts(db, selectedPlayerId.value)
    if (!isEditingDetail.value) {
      editFields.value.pos = currentClubContract(detailContracts.value)?.pos ?? editFields.value.pos
    }
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  }
}

function startEditDetail() {
  const r = selectedRow()
  if (!r) return
  setEditFieldsFromRow(r)
  isEditingDetail.value = true
}
function cancelEditDetail() { isEditingDetail.value = false }

async function applyEditDetail() {
  const r = selectedRow()
  if (!r) return
  savingPlayer.value = true
  try {
    const currentContract = currentClubContract(detailContracts.value)
    const nextPos = editFields.value.pos.trim() || null
    const now = Timestamp.now()
    const patch = {
      name: editFields.value.name.trim(), nameEn: formatEnglishShortName(editFields.value.nameEn) || null,
      nameFull: editFields.value.nameFull.trim() || null, birth: editFields.value.birth.trim() || null,
      height: editFields.value.height ? Number(editFields.value.height) : null,
      foot: editFields.value.foot || null, nation: editFields.value.nation.trim() || null,
      birthKey: normalizePlayerSearch(editFields.value.birth),
      nameFullKey: normalizePlayerSearch(editFields.value.nameFull),
      searchTerms: buildPlayerSearchTerms(editFields.value),
      currentPos: nextPos, updatedAt: now, updatedBy: 'manage-ui',
    }
    const batch = writeBatch(db)
    batch.set(doc(db, 'players', r.player.id), patch, { merge: true })
    if (currentContract) {
      batch.set(doc(db, 'players', r.player.id, 'contracts', currentContract.id), {
        pos: nextPos, updatedAt: now, updatedBy: 'manage-ui',
      }, { merge: true })
      batch.set(doc(db, 'teams', currentContract.teamId, 'squad', r.player.id), {
        name: patch.name, no: currentContract.no ?? '', pos: nextPos ?? '',
        contractId: currentContract.id, since: currentContract.from,
      }, { merge: true })
    }
    await batch.commit()
    await invalidatePlayerRosters(detailContracts.value.map(c => c.teamId))
    Object.assign(r.player, patch)
    if (currentContract) {
      currentContract.pos = nextPos
      const rowContract = r.contracts.find(c => c.id === currentContract.id)
      if (rowContract) rowContract.pos = nextPos
    }
    allPlayersCache = null
    isEditingDetail.value = false
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  } finally {
    savingPlayer.value = false
  }
}

// ---- 이적/계약 추가 ----
const transferOpen = ref(false)
const transferForm = ref({
  teamId: '', no: '', pos: '', transferType: 'TRANSFER' as NonNullable<PlayerContract['transferType']> | 'NUMBER_CHANGE',
  from: '', fee: '', currency: 'EUR',
})
function openTransfer() {
  const r = selectedRow()
  const currentContract = currentClubContract(detailContracts.value)
  transferForm.value = {
    teamId: currentContract?.teamId ?? r?.player.currentTeamId ?? '',
    no: '', pos: currentContract?.pos ?? (r ? (contractForFilter(r)?.pos ?? '') : ''), transferType: 'TRANSFER',
    from: todayLabel(), fee: '', currency: 'EUR',
  }
  transferOpen.value = true
}
async function submitTransfer() {
  const r = selectedRow()
  if (!r || !transferForm.value.from.trim()) return
  const numberChange = transferForm.value.transferType === 'NUMBER_CHANGE'
  const currentTeamId = currentClubContract(detailContracts.value)?.teamId ?? r.player.currentTeamId ?? ''
  const targetTeamId = numberChange ? currentTeamId : transferForm.value.teamId
  if (!targetTeamId) {
    detailError.value = numberChange ? '현재 소속팀을 확인할 수 없습니다.' : '이적할 팀을 선택하세요.'
    return
  }
  const targetTeam = transferTeams.value.find(team => team.id === targetTeamId)
  if (targetTeamId !== OTHER_LEAGUE && !targetTeam) {
    detailError.value = '서버에 등록된 클럽팀을 선택하세요. 국가대표·테스트 팀은 이적 대상으로 선택할 수 없습니다.'
    return
  }
  savingPlayer.value = true
  detailError.value = ''
  try {
    if (targetTeamId === OTHER_LEAGUE) {
      await departToOtherLeague(db, r.player.id, transferForm.value.from.trim())
    } else {
      await transferPlayer(db, r.player.id, r.player.name, {
        teamId: targetTeamId, no: transferForm.value.no || undefined, pos: transferForm.value.pos || undefined,
        leagueId: targetTeam?.currentLeagueId || (numberChange ? currentClubContract(detailContracts.value)?.leagueId : undefined), competitionType: 'league',
        transferType: numberChange ? 'TRANSFER' : transferForm.value.transferType,
        from: transferForm.value.from.trim(),
        fee: transferForm.value.fee ? Number(transferForm.value.fee) : undefined,
        currency: transferForm.value.fee ? transferForm.value.currency : undefined,
      })
    }
    await invalidatePlayerRosters([currentTeamId, targetTeamId === OTHER_LEAGUE ? '' : targetTeamId])
    await loadDetailContracts()
    await loadPlayers()
    transferOpen.value = false
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  } finally {
    savingPlayer.value = false
  }
}

// ---- 은퇴 처리 — transferPlayer와 달리 옮겨갈 팀이 없어서 별도 버튼으로 뺀다 ----
async function submitRetire() {
  const r = selectedRow()
  if (!r) return
  if (!confirm(`${r.player.name} 선수를 은퇴 처리하시겠습니까? (모든 팀 스쿼드에서 빠집니다)`)) return
  savingPlayer.value = true
  detailError.value = ''
  try {
    await retirePlayer(db, r.player.id)
    await invalidatePlayerRosters([currentClubContract(detailContracts.value)?.teamId ?? r.player.currentTeamId ?? ''])
    await loadDetailContracts()
    await loadPlayers()
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  } finally {
    savingPlayer.value = false
  }
}

// ---- 계약 한 건 수정/삭제(오타 등 교정용) ----
const editingContractId = ref<string | null>(null)
const editContract = ref({ from: '', to: '', no: '', pos: '', current: false })
function openEditContract(c: PlayerContract) {
  editingContractId.value = c.id
  editContract.value = { from: c.from, to: c.to ?? '', no: c.no ?? '', pos: c.pos ?? '', current: c.to === null }
}
function cancelEditContract() { editingContractId.value = null }
async function submitEditContract() {
  const r = selectedRow()
  if (!r || !editingContractId.value) return
  savingPlayer.value = true
  detailError.value = ''
  try {
    await updatePlayerContract(db, r.player.id, editingContractId.value, {
      from: editContract.value.from.trim(), to: editContract.value.current ? null : (editContract.value.to.trim() || null),
      no: editContract.value.no.trim() || null, pos: editContract.value.pos.trim() || null,
    })
    await invalidatePlayerRosters([detailContracts.value.find(c => c.id === editingContractId.value)?.teamId ?? ''])
    // 저장이 끝난 즉시 편집창을 닫아 적용 여부를 바로 알 수 있게 한다.
    editingContractId.value = null
    await loadDetailContracts()
    await loadPlayers()
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  } finally {
    savingPlayer.value = false
  }
}
async function removeContract(c: PlayerContract) {
  const r = selectedRow()
  if (!r) return
  if (!confirm(`${teamLabel(c.teamId)} 계약(${c.from} ~ ${c.to ?? '진행중'})을 삭제하시겠습니까?`)) return
  try {
    await deletePlayerContract(db, r.player.id, c.id)
    await invalidatePlayerRosters([c.teamId])
    await loadDetailContracts()
  } catch (e) {
    detailError.value = e instanceof Error ? e.message : String(e)
  }
}

// ---- 선수 추가 ----
const addOpen = ref(false)
const savingNewPlayer = ref(false)
const newPlayerError = ref('')
const newPlayer = ref({
  name: '', nameEn: '', nameFull: '', birth: '', height: '', foot: '' as '' | 'L' | 'R' | 'B',
  nation: '', teamId: '', no: '', pos: '', from: '',
  transferType: 'TRANSFER' as 'YOUTH' | 'FREE' | 'TRANSFER', fee: '', currency: 'EUR',
})

function formatBirth(value: string): string {
  const digits = value.replace(/\D/g, '').slice(0, 8)
  if (digits.length < 4) return digits
  if (digits.length === 4) return `${digits}.`
  if (digits.length < 6) return `${digits.slice(0, 4)}.${digits.slice(4)}`
  if (digits.length === 6) return `${digits.slice(0, 4)}.${digits.slice(4)}.`
  return `${digits.slice(0, 4)}.${digits.slice(4, 6)}.${digits.slice(6)}`
}

function inputNewPlayerBirth(event: Event) {
  const input = event.target as HTMLInputElement
  const formatted = formatBirth(input.value)
  input.value = formatted
  newPlayer.value.birth = formatted
}

function keydownNewPlayerBirth(event: KeyboardEvent) {
  const input = event.target as HTMLInputElement
  if (event.key !== 'Backspace' || input.selectionStart !== input.value.length || input.selectionEnd !== input.value.length || !input.value.endsWith('.')) return
  event.preventDefault()
  const value = input.value.slice(0, -1)
  input.value = value
  newPlayer.value.birth = value
}

function inputNewPlayerNumber(event: Event) {
  const input = event.target as HTMLInputElement
  const value = input.value.replace(/\D/g, '')
  input.value = value
  newPlayer.value.no = value
}

function inputNewPlayerFrom(event: Event) {
  const input = event.target as HTMLInputElement
  const formatted = formatBirth(input.value)
  input.value = formatted
  newPlayer.value.from = formatted
}

function keydownNewPlayerFrom(event: KeyboardEvent) {
  const input = event.target as HTMLInputElement
  if (event.key !== 'Backspace' || input.selectionStart !== input.value.length || input.selectionEnd !== input.value.length || !input.value.endsWith('.')) return
  event.preventDefault()
  const value = input.value.slice(0, -1)
  input.value = value
  newPlayer.value.from = value
}

function openAddPlayer() {
  newPlayerRequestId = crypto.randomUUID()
  addOpen.value = true
  newPlayerError.value = ''
  newPlayer.value = {
    name: '', nameEn: '', nameFull: '', birth: '', height: '', foot: '', nation: '',
    teamId: selectedTeamFilter.value, no: '', pos: '',
    from: todayLabel(), transferType: 'TRANSFER', fee: '', currency: 'EUR',
  }
}
function cancelAddPlayer() { addOpen.value = false }

async function findDuplicatePlayers(): Promise<PlayerRow[]> {
  const players = await loadAllPlayersForSearch(true)
  const newNames = new Set([newPlayer.value.name, newPlayer.value.nameEn, newPlayer.value.nameFull]
    .map(normalizePlayerSearch).filter(Boolean))
  const newBirth = normalizePlayerSearch(newPlayer.value.birth)
  return players.filter(player => {
    const playerNames = [player.name, player.nameEn, player.nameFull]
      .map(value => normalizePlayerSearch(value ?? '')).filter(Boolean)
    const sameName = playerNames.some(value => newNames.has(value))
    const sameBirth = Boolean(newBirth && normalizePlayerSearch(player.birth ?? '') === newBirth)
    return sameName || sameBirth
  }).slice(0, 8)
}

async function submitAddPlayer() {
  const name = newPlayer.value.name.trim()
  if (!name) { newPlayerError.value = '선수 이름은 필수입니다.'; return }
  if (!newPlayer.value.teamId) { newPlayerError.value = '소속팀을 선택하세요.'; return }
  if (!newPlayer.value.from.trim()) { newPlayerError.value = '입단일을 입력하세요.'; return }
  savingNewPlayer.value = true
  newPlayerError.value = ''
  try {
    const duplicates = await findDuplicatePlayers()
    if (duplicates.length) {
      const lines = duplicates.map(player =>
        `- ${player.name}${player.nameFull ? ` / ${player.nameFull}` : ''} · ${player.birth || '생년월일 없음'} · ${teamLabel(player.currentTeamId ?? '') || '소속팀 없음'}`,
      )
      if (!confirm(`중복 가능성이 있는 선수가 있습니다.\n\n${lines.join('\n')}\n\n그래도 새 선수로 추가하시겠습니까?`)) return
    }
    const startYear = Number(selectedSeason.value.slice(0, 4))
    await backendRequest('/api/v1/player-requests/create-player', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        requestId: newPlayerRequestId, name, nameEn: formatEnglishShortName(newPlayer.value.nameEn),
        nameFull: newPlayer.value.nameFull.trim(), birth: newPlayer.value.birth.trim().replaceAll('.', '-'),
        height: newPlayer.value.height ? Number(newPlayer.value.height) : null,
        foot: newPlayer.value.foot, nation: newPlayer.value.nation.trim(),
        teamId: newPlayer.value.teamId, no: newPlayer.value.no, pos: newPlayer.value.pos,
        leagueId: selectedLeague.value, seasonId: `${startYear}${startYear + 1}`,
        kind: newPlayer.value.transferType, fromDate: newPlayer.value.from.trim().replaceAll('.', '-'),
        fee: newPlayer.value.fee ? Number(newPlayer.value.fee) : null,
        currency: newPlayer.value.fee ? newPlayer.value.currency : '',
      }),
    })
    allPlayersCache = null
    addOpen.value = false
    await loadPlayers()
  } catch (e) {
    newPlayerError.value = e instanceof Error ? e.message : String(e)
  } finally {
    savingNewPlayer.value = false
  }
}
</script>

<template>
  <div class="page">
    <div class="frame">
      <header>
        <NuxtLink v-if="returnRequestId" :to="{ path: '/manage/player-requests', query: { approvedId: returnRequestId, league: returnLeague } }" class="back">← 선수 등록 요청으로</NuxtLink>
        <NuxtLink v-else to="/manage" class="back">← 데이터 관리</NuxtLink>
        <h1>선수 관리</h1>
        <button class="add" @click="openAddPlayer">+ 선수 추가</button>
      </header>

      <p v-if="loadError" class="errBanner">{{ loadError }}</p>

      <div v-if="addOpen" class="addForm">
        <div class="addFormRow">
          <label>소속팀
            <TeamSearchSelect v-model="newPlayer.teamId" :teams="leagueTeams" />
          </label>
        </div>
        <div class="addFormRow threeFields">
          <label>이름<input v-model="newPlayer.name" placeholder="예: 부카요 사카"></label>
          <label>영문명<input v-model="newPlayer.nameEn"></label>
          <label>정식 영문명<input v-model="newPlayer.nameFull"></label>
        </div>
        <div class="addFormRow threeFields">
          <label>생년월일<input :value="newPlayer.birth" inputmode="numeric" maxlength="10" placeholder="YYYY.MM.DD" @input="inputNewPlayerBirth" @keydown="keydownNewPlayerBirth"></label>
          <label>키(cm)<input v-model="newPlayer.height" type="number"></label>
          <label>주발
            <select v-model="newPlayer.foot">
              <option value="" disabled hidden>선택</option>
              <option value="L">왼발</option>
              <option value="R">오른발</option>
              <option value="B">양발</option>
            </select>
          </label>
        </div>
        <div class="addFormRow threeFields">
          <label>국적<FifaAssociationSelect v-model="newPlayer.nation" /></label>
          <label>등번호<input :value="newPlayer.no" inputmode="numeric" @input="inputNewPlayerNumber"></label>
          <label>포지션
            <select v-model="newPlayer.pos" class="positionSelect">
              <option value="">선택</option>
              <option value="GK">GK</option>
              <option value="FW">FW</option>
              <option value="MF">MF</option>
              <option value="DF">DF</option>
            </select>
          </label>
        </div>
        <div class="addFormRow">
          <label>입단일<input :value="newPlayer.from" inputmode="numeric" maxlength="10" placeholder="YYYY.MM.DD" @input="inputNewPlayerFrom" @keydown="keydownNewPlayerFrom"></label>
          <label>영입 유형
            <select v-model="newPlayer.transferType">
              <option value="TRANSFER">이적(영입)</option>
              <option value="FREE">자유계약</option>
              <option value="YOUTH">유스 승격</option>
            </select>
          </label>
          <label>이적료(선택)<input v-model="newPlayer.fee" type="number" placeholder="예: 5000000"></label>
          <label>통화
            <select v-model="newPlayer.currency" :disabled="!newPlayer.fee">
              <option value="EUR">EUR</option>
              <option value="GBP">GBP</option>
              <option value="USD">USD</option>
              <option value="KRW">KRW</option>
            </select>
          </label>
        </div>
        <p v-if="newPlayerError" class="addFormError">{{ newPlayerError }}</p>
        <div class="addFormActions">
          <button :disabled="savingNewPlayer" class="applyBtn" @click="submitAddPlayer">저장</button>
          <button @click="cancelAddPlayer">취소</button>
        </div>
      </div>

      <div class="searchRow">
        <label class="searchLabel">검색
          <input v-model="nameSearch" placeholder="p_id·이름·영문명·정식 영문명·생년월일 검색 — 전체 선수 대상" class="nameSearchInput">
        </label>
      </div>
      <div class="toolbar">
        <div class="filters">
          <label>리그
            <select v-model="selectedLeague" :disabled="!!nameSearch.trim()">
              <option v-for="l in LEAGUES" :key="l.id" :value="l.id">{{ l.label }}</option>
            </select>
          </label>
          <label>시즌
            <select v-model="selectedSeason" :disabled="!!nameSearch.trim()">
              <option v-for="s in seasons" :key="s">{{ s }}</option>
            </select>
          </label>
          <label>팀
            <select v-model="selectedTeamFilter" :disabled="!!nameSearch.trim()">
              <option value="">전체</option>
              <option v-for="t in leagueTeams" :key="t.id" :value="t.id">{{ t.nameKr || t.name }}</option>
            </select>
          </label>
        </div>
        <span>{{ (loading || searching || profileLoading) ? '불러오는 중...' : loadError ? '조회 실패' : `${filteredRows.length}명` }}</span>
      </div>

      <div class="playerTable">
        <div class="playerHead">
          <button class="sortHead" :class="{ active: tableSort === 'id' }" @click="toggleTableSort('id')">p_id <span>{{ tableSortIndicator('id') }}</span></button>
          <span>선수명</span>
          <button class="sortHead" :class="{ active: tableSort === 'position' }" @click="toggleTableSort('position')">포지션 <span>{{ tableSortIndicator('position') }}</span></button>
          <button class="sortHead" :class="{ active: tableSort === 'number' }" @click="toggleTableSort('number')">등번호 <span>{{ tableSortIndicator('number') }}</span></button>
          <span>소속팀</span><span>국적</span><span>생년월일</span>
        </div>
        <div v-if="!loading && !searching && !loadError && !filteredRows.length" class="playerEmpty">조건에 맞는 선수가 없습니다.</div>
        <template v-for="r in pagedRows" :key="r.player.id">
          <div class="playerRow" :class="{ open: selectedPlayerId === r.player.id }" @click="toggleDetail(r)">
            <span class="playerIdCell">{{ r.player.id }}</span>
            <span class="nameCell">{{ r.player.name || '불러오는 중…' }}</span>
            <span>{{ contractForFilter(r)?.pos || '-' }}</span>
            <span>{{ contractForFilter(r)?.no || '-' }}</span>
            <span>{{ teamLabel(contractForFilter(r)?.teamId ?? '') }}</span>
            <span>{{ r.player.nation || '-' }}</span>
            <span>{{ r.player.birth || '-' }}</span>
          </div>
          <div v-if="selectedPlayerId === r.player.id" :id="`player-detail-${r.player.id}`" class="detail">
            <div class="detailHead">
              <h2>{{ r.player.name }} 상세 정보 <small class="playerIdCell">p_id: {{ r.player.id }}</small></h2>
              <div class="detailActions">
                <template v-if="isEditingDetail">
                  <button class="applyBtn" :disabled="savingPlayer" @click="applyEditDetail">적용</button>
                  <button @click="cancelEditDetail">취소</button>
                </template>
                <template v-else>
                  <button @click="startEditDetail">수정</button>
                  <button class="transferBtn" @click="openTransfer">이적/등번호 변경</button>
                  <button class="retireBtn" @click="submitRetire">은퇴 처리</button>
                  <button v-if="manager && r.player.name" class="retireBtn" @click="deleteTarget = r.player; deleteName = ''; deleteError = ''">삭제</button>
                  <button @click="closeDetail">닫기</button>
                </template>
              </div>
            </div>

            <p v-if="detailError" class="addFormError">{{ detailError }}</p>

            <div class="fields">
              <label>이름<input v-model="editFields.name" :disabled="!isEditingDetail"></label>
              <label>영문명<input v-model="editFields.nameEn" :disabled="!isEditingDetail"></label>
              <label>정식 영문명<input v-model="editFields.nameFull" :disabled="!isEditingDetail"></label>
              <label>생년월일<input v-model="editFields.birth" :disabled="!isEditingDetail" placeholder="YYYY.MM.DD"></label>
              <label>키(cm)<input v-model="editFields.height" :disabled="!isEditingDetail" type="number"></label>
              <label>주발
                <select v-model="editFields.foot" :disabled="!isEditingDetail">
                  <option value="">-</option>
                  <option value="L">왼발</option>
                  <option value="R">오른발</option>
                  <option value="B">양발</option>
                </select>
              </label>
              <label>국적<FifaAssociationSelect v-model="editFields.nation" :disabled="!isEditingDetail" /></label>
              <label>포지션
                <select v-model="editFields.pos" class="positionSelect" :disabled="!isEditingDetail">
                  <option value="" disabled hidden>선택</option>
                  <option value="GK">GK</option>
                  <option value="FW">FW</option>
                  <option value="MF">MF</option>
                  <option value="DF">DF</option>
                </select>
              </label>
            </div>

            <div v-if="transferOpen" class="transferForm">
              <label>이적할 팀
                <TeamSearchSelect v-model="transferForm.teamId" :teams="transferTeams" :disabled="savingPlayer" allow-other-league search-only />
              </label>
              <label>이적일<input v-model="transferForm.from" placeholder="YYYY.MM.DD"></label>
              <template v-if="transferForm.teamId !== OTHER_LEAGUE">
                <label>등번호<input v-model="transferForm.no"></label>
                <label>포지션<input v-model="transferForm.pos"></label>
              <label>유형
                <select v-model="transferForm.transferType">
                  <option value="TRANSFER">이적</option>
                  <option value="LOAN">임대</option>
                  <option value="LOAN_RETURN">임대복귀</option>
                  <option value="FREE">자유계약</option>
                  <option value="NUMBER_CHANGE">등번호 변경</option>
                </select>
              </label>
                <label>이적료(선택)<input v-model="transferForm.fee" type="number" placeholder="예: 5000000"></label>
                <label>통화
                  <select v-model="transferForm.currency" :disabled="!transferForm.fee">
                    <option value="EUR">EUR</option>
                    <option value="GBP">GBP</option>
                    <option value="USD">USD</option>
                    <option value="KRW">KRW</option>
                  </select>
                </label>
              </template>
              <span v-if="transferForm.transferType === 'NUMBER_CHANGE'" class="addFromHint">현재 소속팀은 유지하고 등번호와 포지션만 변경합니다.</span>
              <span v-else-if="transferForm.teamId === OTHER_LEAGUE" class="addFromHint">서버에 등록되지 않은 팀으로 나가는 경우에만 선택하세요. 기존 계약과 스쿼드만 정리하며, 임의 팀코드나 새 계약은 만들지 않습니다.</span>
              <span v-else class="addFromHint">오늘({{ todayLabel() }})부터 새 팀 소속으로 등록되고, 이전 팀 스쿼드에선 자동으로 빠집니다.</span>
              <div class="addActions">
                <button :disabled="!transferForm.teamId || savingPlayer" class="applyBtn" @click="submitTransfer">확정</button>
                <button @click="transferOpen = false">취소</button>
              </div>
            </div>

            <div class="contractHistory">
              <b>소속 이력</b>
              <div v-if="!detailContracts.length" class="contractEmpty">등록된 계약이 없습니다.</div>
              <section v-for="group in contractGroups" :key="group.type" class="contractGroup">
                <h3>{{ group.label }}</h3>
                <div v-for="c in group.contracts" :key="c.id" class="contractRow" :class="{ current: c.to === null && group.type !== 'national' }">
                  <template v-if="editingContractId === c.id">
                    <div class="editContractFields">
                      <input v-model="editContract.from" placeholder="시작일">
                      <input v-model="editContract.to" placeholder="종료일" :disabled="editContract.current">
                      <label class="currentToggle"><input v-model="editContract.current" type="checkbox"> 진행중</label>
                      <input v-model="editContract.no" placeholder="등번호">
                      <input v-model="editContract.pos" placeholder="포지션">
                      <span class="contractRowActions">
                        <button class="contractActionBtn" :disabled="savingPlayer" @click="submitEditContract">{{ savingPlayer ? '적용 중...' : '적용' }}</button>
                        <button class="contractActionBtn" :disabled="savingPlayer" @click="cancelEditContract">취소</button>
                      </span>
                    </div>
                  </template>
                  <template v-else>
                    <span class="teamNameGroup">{{ teamLabel(c.teamId) }}</span>
                    <span>{{ c.from }} ~ {{ c.to ?? '진행중' }}</span>
                    <span>{{ c.no ? `#${c.no}` : '-' }} {{ c.pos || '' }}</span>
                    <span class="contractRowActions">
                      <button class="contractActionBtn" @click="openEditContract(c)">수정</button>
                      <button class="contractActionBtn contractRemoveBtn" @click="removeContract(c)">삭제</button>
                    </span>
                  </template>
                </div>
              </section>
            </div>
          </div>
        </template>
      </div>
      <nav v-if="filteredRows.length" class="playerPagination" aria-label="선수 목록 페이지">
        <button :disabled="currentPage <= 1 || loading || searching || profileLoading" @click="closeDetail(); currentPage--">이전</button>
        <span>{{ currentPage }} / {{ pageCount }} 페이지 · 페이지당 {{ pageSize }}명</span>
        <button :disabled="currentPage >= pageCount || loading || searching || profileLoading" @click="closeDetail(); currentPage++">다음</button>
      </nav>
    </div>
  </div>
  <div v-if="deleteTarget" class="deleteBackdrop" role="presentation" @click.self="!deletingPlayer && (deleteTarget = null)">
    <div class="deleteDialog" role="dialog" aria-modal="true" aria-labelledby="deletePlayerTitle">
      <h2 id="deletePlayerTitle">선수 삭제 확인</h2>
      <p><strong>{{ deleteTarget.name }}</strong> ({{ deleteTarget.id }}) 선수와 연결된 소속·등록 요청 기록을 삭제합니다. 되돌릴 수 없습니다.</p>
      <label>확인을 위해 선수 이름을 그대로 입력하세요<input v-model="deleteName" :disabled="deletingPlayer" :placeholder="deleteTarget.name" autocomplete="off"></label>
      <p v-if="deleteError" class="errBanner" role="alert">{{ deleteError }}</p>
      <div class="deleteDialogActions"><button :disabled="deletingPlayer" @click="deleteTarget = null">취소</button><button class="retireBtn" :disabled="deletingPlayer || deleteName !== deleteTarget.name" @click="confirmDeletePlayer">{{ deletingPlayer ? '삭제 중...' : '선수 삭제' }}</button></div>
    </div>
  </div>
</template>

<style scoped>
.deleteBackdrop{position:fixed;inset:0;z-index:1000;background:#000b;display:grid;place-items:center;padding:16px}.deleteDialog{width:min(460px,100%);background:#19222e;border:1px solid #607086;border-radius:10px;padding:24px;color:#edf3f9;box-shadow:0 15px 50px #0008}.deleteDialog p{line-height:1.5}.deleteDialog label{display:grid;gap:8px}.deleteDialog input{font:inherit;padding:10px;background:#101820;color:#fff;border:1px solid #607086;border-radius:5px}.deleteDialogActions{display:flex;justify-content:flex-end;gap:8px;margin-top:20px}
.page{width:1280px;height:800px;background:#0b0f17;color:#eee;padding:28px;box-sizing:border-box;overflow-y:auto}.frame{min-height:100%;border:1px solid #29313b;background:#151a21;padding:24px;box-sizing:border-box}header{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:20px;border-bottom:1px solid #29313b;padding-bottom:18px}h1{text-align:center;font-size:26px;margin:0}.back{justify-self:start;color:#9da7b3;text-decoration:none}.add{justify-self:end;background:#f0b429;border:0;padding:10px 16px;font-weight:800;border-radius:4px;cursor:pointer}
.errBanner{margin:12px 0 0;padding:8px 12px;background:rgba(241,106,106,.12);border:1px solid rgba(241,106,106,.4);border-radius:4px;color:#f16a6a;font-size:12px}
.addForm{margin-top:12px;padding:14px;display:flex;flex-direction:column;gap:10px;border:1px solid rgba(240,180,41,.4);border-radius:6px;background:rgba(240,180,41,.05)}
.addFormRow{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.addFormRow.threeFields{grid-template-columns:repeat(3,minmax(0,1fr))}
.addForm label{display:flex;flex-direction:column;gap:4px;color:rgba(255,255,255,.5);font-size:11px}
.addForm input,.addForm select{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:4px;color:#fff;padding:7px;font-size:12px}
.addFormError{grid-column:1/-1;color:#f16a6a;font-size:12px;margin:0}
.addFormActions{grid-column:1/-1;display:flex;gap:8px}
.addFormActions button{padding:8px 16px;border-radius:4px;border:1px solid rgba(255,255,255,.15);background:transparent;color:#ddd;cursor:pointer;font-size:12px}
.toolbar{display:flex;justify-content:space-between;align-items:center;margin:20px 0;color:#aab3be}.filters{display:flex;gap:18px;align-items:center}select{margin-left:10px;background:#202731;color:#fff;border:1px solid #4a5563;padding:8px 28px 8px 10px;border-radius:4px}
select option{background:#202731;color:#fff}
.positionSelect option[value=""]{display:none}
.searchRow{margin-top:16px;padding:12px 14px;background:rgba(240,180,41,.1);border:1px solid rgba(240,180,41,.4);border-radius:6px}
.searchLabel{display:flex;align-items:center;gap:10px;color:#f0b429;font-weight:800;font-size:13px}
.nameSearchInput{flex:1;background:#11161d;color:#fff;border:1px solid rgba(240,180,41,.5);padding:9px 12px;border-radius:4px;width:100%;max-width:420px;box-sizing:border-box;font-size:13px}
.playerTable{border:1px solid #303a48;border-radius:5px;overflow:hidden}
.playerHead,.playerRow{display:grid;grid-template-columns:minmax(104px,1fr) 1.4fr .8fr .6fr 1.2fr .9fr 1fr;align-items:center;gap:16px;padding:10px 14px}
.playerIdCell{font-family:monospace;color:#9edce8;font-size:12px;overflow-wrap:anywhere}
.playerPagination{display:flex;align-items:center;justify-content:center;gap:16px;margin-top:18px;color:#aab3be;font-size:13px}
.playerPagination button{background:#26303e;border:1px solid #465366;border-radius:4px;color:#fff;padding:8px 16px;cursor:pointer}
.playerPagination button:disabled{opacity:.45;cursor:default}
.playerHead{background:#202731;color:#8f9baa;font-size:12px;font-weight:800}
.sortHead{display:flex;align-items:center;gap:5px;width:max-content;padding:0;border:0;background:transparent;color:inherit;font:inherit;cursor:pointer}
.sortHead span{font-size:10px;color:#687483}.sortHead:hover,.sortHead.active{color:#f0b429}.sortHead.active span{color:#f0b429}
.playerRow{border-top:1px solid #2a3340;background:#171d25;color:#eee;font-size:14px;cursor:pointer}
.playerRow:hover{background:#242d38}
.playerRow.open{background:#242d38;box-shadow:inset 3px 0 0 #f0b429}
.nameCell{font-weight:700}
.playerEmpty{padding:20px;text-align:center;color:#77818d;font-size:13px}
.detail{padding:18px;border-top:2px solid #f0b429;background:#1c222b}.detailHead{display:flex;justify-content:space-between;align-items:center}.detailHead h2{margin:0;font-size:16px}.detailActions{display:flex;gap:8px}
.detailHead button{background:transparent;color:#ddd;border:1px solid #596474;padding:6px 12px;border-radius:3px;cursor:pointer;font-size:12px}
.detailHead .applyBtn{background:#f0b429;color:#191919;border-color:#f0b429;font-weight:800}
.detailHead .applyBtn:disabled{opacity:.5;cursor:not-allowed}
.detailHead .transferBtn{color:#7bd3ff;border-color:#2f6a86}
.detailHead .retireBtn{color:#f16a6a;border-color:#7a3a3a}
.fields{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:14px}.fields label{display:flex;flex-direction:column;gap:4px;color:#aab3be;font-size:11px}.fields input,.fields select{margin:0;width:100%;box-sizing:border-box;background:#11161d;color:#fff;border:1px solid #3b4654;padding:7px;border-radius:3px}.fields input:disabled,.fields select:disabled{color:#7f8996;background:#171c23;border-color:#2a323d;cursor:not-allowed}
.transferForm{display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:8px;padding:12px;margin-top:14px;border:1px solid rgba(123,211,255,.35);border-radius:6px;background:rgba(123,211,255,.05)}
.transferForm label{display:flex;flex-direction:column;gap:4px;color:rgba(255,255,255,.55);font-size:11px}
.transferForm input,.transferForm select{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:4px;color:#fff;padding:7px;font-size:12px}
.addFromHint{grid-column:1/-1;color:rgba(255,255,255,.45);font-size:11px}
.addActions{grid-column:1/-1;display:flex;gap:8px}
.addActions button{padding:6px 14px;border-radius:4px;border:1px solid rgba(255,255,255,.15);background:transparent;color:#ddd;cursor:pointer;font-size:12px}
.contractHistory{margin-top:16px;border-top:1px solid #303a48;padding-top:12px}.contractGroup{margin-top:14px}.contractGroup h3{margin:0 0 4px;color:#f0b429;font-size:12px}
.contractEmpty{margin-top:8px;color:#77818d;font-size:12px}
.contractRow{display:grid;grid-template-columns:1.6fr 1.6fr 1.2fr auto;align-items:center;gap:8px;padding:8px 0;border-top:1px solid #232b36;font-size:12px;color:rgba(255,255,255,.8)}.contractRow.current{color:#f0b429}
.teamNameGroup{font-weight:700}
.contractRowActions{display:flex;gap:4px;justify-self:end}.contractActionBtn{background:transparent;color:#9da7b3;border:1px solid #596474;border-radius:3px;padding:4px 8px;font-size:10px;cursor:pointer}.contractRemoveBtn{color:#f16a6a;border-color:#7a3a3a}
.editContractFields{grid-column:1/-1;display:grid;grid-template-columns:1fr 1fr auto 1fr 1fr auto;gap:6px;align-items:center}.editContractFields input{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:4px;color:#fff;padding:6px;font-size:11px}.currentToggle{display:flex;align-items:center;gap:4px;color:rgba(255,255,255,.6);font-size:11px;white-space:nowrap}
.applyBtn{background:#f0b429!important;color:#191919!important;border-color:#f0b429!important;font-weight:700}
</style>
