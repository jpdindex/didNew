<script setup lang="ts">
import { collection, doc, onSnapshot, updateDoc, runTransaction, Timestamp, type Firestore } from 'firebase/firestore'
import type { StadiumDoc, TeamDoc } from '~/types/schema'
import { GRASS_PATTERNS, GRASS_LINE_OPTIONS, grassBackground, stadiumGrass, stadiumGrassCode, type GrassPattern, type GrassLines } from '~/utils/grass'
import { canAccessManagement } from '~/utils/managementAccess'
const { $db, $auth } = useNuxtApp()
const db = $db as Firestore
const teams = ref<(TeamDoc & { id: string })[]>([])
const teamsLoading = ref(true)
const teamsError = ref('')
type GrassRow = StadiumDoc & { id: string; pattern: GrassPattern; lines: GrassLines; saving: boolean; error: string }
const stadiumRows = ref<GrassRow[]>([])
const grassSearch = ref('')
const grassNotice = ref('')
const grassFormOpen = ref(false)
const grassCreating = ref(false)
const grassFormError = ref('')
const grassForm = ref({ id: '', name: '', homeTeamId: '', pattern: 1 as GrassPattern, lines: 9 as GrassLines })
const grassTeams = computed(() => teams.value.filter(team => ['EPL', 'LALIGA'].includes(team.currentLeagueId || ''))
  .sort((a, b) => (a.nameKr || a.name).localeCompare(b.nameKr || b.name, 'ko')))
const leagues = ref<{ id: string; name: string }[]>([])
const grassLeague = ref('')
const grassLeagueOptions = computed(() => ['EPL', 'LALIGA']
  .map(id => ({ id, name: leagues.value.find(league => league.id === id)?.name || (id === 'EPL' ? 'EPL' : '라리가') })))
function stadiumForTeam(team: TeamDoc & { id: string }) {
  return stadiumRows.value.find(stadium => team.stadiumId ? stadium.id === team.stadiumId : stadium.homeTeamId === team.id)
}
const filteredGrassTeams = computed(() => {
  const term = grassSearch.value.trim().toLowerCase()
  return grassTeams.value.map(team => ({ team, stadium: stadiumForTeam(team) }))
    .filter(({ team, stadium }) => (!grassLeague.value || team.currentLeagueId === grassLeague.value)
      && (!term || `${team.id} ${team.name} ${team.nameKr || ''} ${stadium?.id || ''} ${stadium?.name || ''} ${stadium?.nameKr || ''}`.toLowerCase().includes(term)))
})
function beginGrassStadium(teamId: string) {
  grassForm.value = { id: teams.value.find(team => team.id === teamId)?.stadiumId || '', name: '', homeTeamId: teamId, pattern: 1, lines: 9 }
  grassFormError.value = ''
  grassFormOpen.value = true
}
function grassActor() {
  const user = $auth.currentUser
  if (!user || !canAccessManagement(user.email)) throw new Error('관리자만 잔디 설정을 저장할 수 있습니다.')
  return user.uid
}
async function saveGrass(row: GrassRow) {
  if (row.saving) return
  row.saving = true
  row.error = ''
  try {
    const updatedBy = grassActor()
    const surface = stadiumGrassCode(row.pattern, row.lines)
    await updateDoc(doc(db, 'stadiums', row.id), { surface, updatedAt: Timestamp.now(), updatedBy })
    row.surface = surface
    grassNotice.value = `${row.nameKr || row.name} 잔디 설정을 저장했습니다.`
  } catch (error) { row.error = error instanceof Error ? error.message : String(error) }
  finally { row.saving = false }
}
async function addGrassStadium() {
  if (grassCreating.value) return
  grassCreating.value = true
  grassFormError.value = ''
  try {
    const updatedBy = grassActor()
    const id = grassForm.value.id.trim(), name = grassForm.value.name.trim()
    if (!id || id.includes('/') || !name) throw new Error('구장 코드와 구장명을 입력하세요. 코드에 /는 사용할 수 없습니다.')
    const teamId = grassForm.value.homeTeamId
    if (!teamId || !grassTeams.value.some(team => team.id === teamId)) throw new Error('팀 관리에 등록된 EPL·라리가 팀을 선택하세요.')
    const surface = stadiumGrassCode(grassForm.value.pattern, grassForm.value.lines)
    const audit = { updatedAt: Timestamp.now(), updatedBy }
    await runTransaction(db, async transaction => {
      const reference = doc(db, 'stadiums', id)
      if ((await transaction.get(reference)).exists()) throw new Error('이미 있는 구장 코드입니다. 목록에서 설정을 수정하세요.')
      const teamRef = teamId ? doc(db, 'teams', teamId) : null
      if (teamRef && !(await transaction.get(teamRef)).exists()) throw new Error('선택한 팀을 찾을 수 없습니다.')
      transaction.set(reference, { name, homeTeamId: teamId || null, surface, ...audit, createdAt: Timestamp.now(), createdBy: updatedBy })
      if (teamRef) transaction.update(teamRef, { stadiumId: id, ...audit })
    })
    const team = teams.value.find(team => team.id === teamId)
    if (team) team.stadiumId = id
    grassFormOpen.value = false
    grassForm.value = { id: '', name: '', homeTeamId: '', pattern: 1, lines: 9 }
    grassNotice.value = `${name} 구장과 잔디 설정을 등록했습니다.`
  } catch (error) { grassFormError.value = error instanceof Error ? error.message : String(error) }
  finally { grassCreating.value = false }
}


// Read registered teams/leagues directly: additions appear without a second registration.
const grassSubscriptions: (() => void)[] = []
onMounted(() => {
  const ready = new Set<string>()
  const loaded = (name: string) => { ready.add(name); teamsLoading.value = ready.size < 3 }
  const failed = (error: Error) => { teamsError.value = error.message; teamsLoading.value = false }
  grassSubscriptions.push(onSnapshot(collection(db, 'teams'), snapshot => {
    teams.value = snapshot.docs.map(item => ({ id: item.id, ...(item.data() as TeamDoc) }))
    loaded('teams')
  }, failed))
  grassSubscriptions.push(onSnapshot(collection(db, 'leagues'), snapshot => {
    leagues.value = snapshot.docs.map(item => ({ id: item.id, name: item.data().nameKr || item.data().name || item.id }))
    loaded('leagues')
  }, failed))
  grassSubscriptions.push(onSnapshot(collection(db, 'stadiums'), snapshot => {
    stadiumRows.value = snapshot.docs.map(item => {
      const stadium = item.data() as StadiumDoc
      const editing = stadiumRows.value.find(row => row.id === item.id)
      if (editing && (editing.saving || stadiumGrassCode(editing.pattern, editing.lines) !== editing.surface)) {
        Object.assign(editing, stadium)
        return editing
      }
      return { ...stadium, id: item.id, ...(stadiumGrass(stadium.surface) ?? { pattern: 1 as GrassPattern, lines: 9 as GrassLines }), saving: false, error: '' }
    })
    loaded('stadiums')
  }, failed))
})
onUnmounted(() => grassSubscriptions.forEach(unsubscribe => unsubscribe()))
</script>
<template>
  <div class="page"><div class="frame">
    <header><NuxtLink class="back" to="/manage">← 데이터 관리</NuxtLink><h1>잔디 상태 관리</h1></header>
      <section class="grassManagement">
        <p>팀 관리에 등록된 EPL·라리가 팀만 표시됩니다. 해당 리그의 새 팀은 자동 반영되며, 미설정 팀은 구장과 잔디를 설정하세요.</p>
        <div class="grassToolbar">
          <input v-model="grassSearch" aria-label="구장·팀 검색" placeholder="구장명 · 팀명 · 구장 코드 검색">
          <select v-model="grassLeague" aria-label="리그"><option value="">전체 리그</option><option v-for="league in grassLeagueOptions" :key="league.id" :value="league.id">{{ league.name }}</option></select>
        </div>
        <form v-if="grassFormOpen" class="addTeamForm" @submit.prevent="addGrassStadium">
          <label>구장 코드<input v-model="grassForm.id" required :disabled="grassCreating" placeholder="예: UK_New Stadium"></label>
          <label>구장명<input v-model="grassForm.name" required :disabled="grassCreating"></label>
          <label>홈 팀<select v-model="grassForm.homeTeamId" required :disabled="grassCreating"><option value="" disabled>등록 팀 선택</option><option v-for="team in grassTeams" :key="team.id" :value="team.id">{{ team.nameKr || team.name }} · {{ team.id }}</option></select></label>
          <label>잔디 색상<select v-model="grassForm.pattern" :disabled="grassCreating"><option v-for="pattern in GRASS_PATTERNS" :key="pattern.value" :value="pattern.value">{{ pattern.label }}</option></select></label>
          <label>잔디 줄수<select v-model="grassForm.lines" :disabled="grassCreating || grassForm.pattern === 0"><option v-for="lines in GRASS_LINE_OPTIONS" :key="lines" :value="lines">{{ lines }}줄</option></select></label>
          <div class="grassPreview" :style="{ background: grassBackground(grassForm.pattern, grassForm.lines) }" aria-label="새 구장 잔디 미리보기" />
          <p class="grassHint">선택한 등록 팀의 홈 구장과 잔디를 함께 설정합니다. 팀 등록은 팀 관리에서 합니다.</p>
          <p v-if="grassFormError" class="addTeamError" role="alert">{{ grassFormError }}</p>
          <div class="addTeamActions"><button type="submit" :disabled="grassCreating">{{ grassCreating ? '저장 중…' : '구장·잔디 등록' }}</button><button type="button" :disabled="grassCreating" @click="grassFormOpen = false">취소</button></div>
        </form>
        <p v-if="teamsError" class="errBanner" role="alert">{{ teamsError }}</p>
        <p v-if="grassNotice" role="status">{{ grassNotice }}</p>
        <p v-if="teamsLoading">불러오는 중…</p>
        <p v-else-if="!filteredGrassTeams.length">표시할 등록 팀이 없습니다. 리그와 검색어를 확인하세요.</p>
        <div v-for="entry in filteredGrassTeams" :key="entry.team.id" class="grassRow" :class="{ 'grassRow--missing': !entry.stadium }">
          <div class="grassIdentity"><strong>{{ entry.team.nameKr || entry.team.name }}</strong><small>{{ entry.team.currentLeagueId }} · {{ entry.team.id }}</small><small v-if="entry.stadium">{{ entry.stadium.nameKr || entry.stadium.name }}</small></div>
          <template v-if="entry.stadium">
            <div class="grassPreview" :style="{ background: grassBackground(entry.stadium.pattern, entry.stadium.lines) }" aria-label="잔디 미리보기" />
            <label>색상<select v-model="entry.stadium.pattern" :disabled="entry.stadium.saving"><option v-for="pattern in GRASS_PATTERNS" :key="pattern.value" :value="pattern.value">{{ pattern.label }}</option></select></label>
            <label>줄수<select v-model="entry.stadium.lines" :disabled="entry.stadium.saving || entry.stadium.pattern === 0"><option v-for="lines in GRASS_LINE_OPTIONS" :key="lines" :value="lines">{{ lines }}줄</option></select></label>
            <button class="add" :disabled="entry.stadium.saving || stadiumGrassCode(entry.stadium.pattern, entry.stadium.lines) === entry.stadium.surface" @click="saveGrass(entry.stadium)">{{ entry.stadium.saving ? '저장 중…' : '저장' }}</button>
            <p v-if="entry.stadium.error" class="errBanner" role="alert">{{ entry.stadium.error }}</p>
          </template>
          <template v-else><span class="grassMissing">구장·잔디 미설정</span><button class="add" @click="beginGrassStadium(entry.team.id)">구장·잔디 설정</button></template>
        </div>
      </section>

  </div></div>
</template>
<style scoped>
.page{width:1280px;height:800px;overflow-y:auto;background:#0b0f17;color:#eee;padding:28px;box-sizing:border-box}.frame{min-height:100%;border:1px solid #29313b;background:#151a21;padding:24px;box-sizing:border-box}header{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:20px;border-bottom:1px solid #29313b;padding-bottom:18px}h1{font-size:26px;margin:0}.back{color:#9da7b3;text-decoration:none}.add{justify-self:end;background:#f0b429;color:#171c22;border:0;padding:10px 16px;font-weight:800;border-radius:4px;cursor:pointer;text-decoration:none}button:disabled{opacity:.45;cursor:default}select,input{background:#202731;color:#fff;border:1px solid #4a5563;padding:8px;border-radius:4px}.errBanner{padding:8px 12px;background:#412329;border:1px solid #ad5555;color:#ffabab}.addTeamForm{margin:16px 0;padding:16px;display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;border:1px solid #7c672f;border-radius:6px}.addTeamForm label{display:flex;flex-direction:column;gap:5px;font-size:12px}.addTeamError{grid-column:1/-1;color:#ffabab}.addTeamActions{grid-column:1/-1;display:flex;gap:12px}.addTeamActions button{padding:8px 16px;background:#202731;color:#fff;border:1px solid #68747e;border-radius:4px}
.grassManagement>p{color:#b8c3cc;line-height:1.6}.grassToolbar{display:flex;gap:14px;justify-content:space-between;margin:16px 0}.grassToolbar input{flex:1;max-width:500px;background:#202731;color:#fff;border:1px solid #4a5563;padding:10px}.grassRow{display:grid;grid-template-columns:minmax(240px,1fr) 130px 180px 135px 80px;align-items:center;gap:16px;padding:16px 0;border-bottom:1px solid #36414c}.grassRow small{display:block;color:#9da7b3;margin-top:5px}.grassRow label{display:flex;flex-direction:column;gap:5px;font-size:12px;color:#9da7b3}.grassRow select{margin:0}.grassRow .errBanner,.grassHint{grid-column:1/-1}.grassPreview{height:76px;border:1px solid #91ac9b;border-radius:4px;position:relative;min-width:110px}.grassPreview:after{content:'';position:absolute;inset:7px;border:1px solid #d7e6cf;background:linear-gradient(90deg,transparent calc(50% - .5px),#d7e6cf calc(50% - .5px),#d7e6cf calc(50% + .5px),transparent calc(50% + .5px))}.grassHint{font-size:12px;color:#b8c3cc;margin:0}
.grassRow--missing{display:flex;gap:16px;padding:10px 0;align-items:center}.grassRow--missing .grassIdentity{display:flex;align-items:center;gap:14px;flex:1;min-width:0}.grassRow--missing .grassIdentity small{margin:0;white-space:nowrap}.grassMissing{font-size:12px;color:#9da7b3;white-space:nowrap}.grassRow--missing .add{padding:7px 12px;white-space:nowrap;flex-shrink:0}
</style>
