<script setup lang="ts">
import { onAuthStateChanged, type Unsubscribe } from 'firebase/auth'

type RequestAlert = { id: string; requestId: string; title: string; detail: string; requesterName?: string; createdAt?: string }

function requestTime(value?: string) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return new Intl.DateTimeFormat('sv-SE', {
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).format(date).replaceAll('-', '.')
}

const { $auth } = useNuxtApp()
const { request } = useBackendApi()
const alerts = ref<RequestAlert[]>([])
const closing = ref<string[]>([])
const visible = computed(() => alerts.value.slice(0, 3))
let unsubscribe: Unsubscribe | undefined
let timer: ReturnType<typeof setInterval> | undefined
let generation = 0
let loading = false

async function refresh(expectedGeneration: number) {
  if (loading) return
  loading = true
  try {
    const result = await request<{ notifications: RequestAlert[] }>('/api/v1/player-requests/notifications')
    if (expectedGeneration === generation) alerts.value = result.notifications
  } catch {
    // A transient backend error must not interrupt the page the user is viewing.
  } finally {
    loading = false
  }
}

async function dismiss(alert: RequestAlert, open: boolean) {
  if (closing.value.includes(alert.id)) return
  closing.value = [...closing.value, alert.id]
  try {
    await request(`/api/v1/player-requests/notifications/${encodeURIComponent(alert.id)}`, { method: 'DELETE' })
    alerts.value = alerts.value.filter(item => item.id !== alert.id)
    if (open) {
      await navigateTo({ path: '/manage/player-requests',
        query: alert.id.startsWith('deleted-') ? {} : { requestId: alert.requestId } })
    }
  } catch {
    // Keep the alert available so the user can retry.
  } finally {
    closing.value = closing.value.filter(id => id !== alert.id)
  }
}

onMounted(() => {
  unsubscribe = onAuthStateChanged($auth, user => {
    generation += 1
    alerts.value = []
    if (timer) clearInterval(timer)
    if (!user) return
    const currentGeneration = generation
    void refresh(currentGeneration)
    timer = setInterval(() => { void refresh(currentGeneration) }, 10000)
  })
})

onUnmounted(() => {
  generation += 1
  unsubscribe?.()
  if (timer) clearInterval(timer)
})
</script>

<template>
  <Teleport to="body">
    <aside v-if="visible.length" class="requestAlerts" aria-label="선수 등록 요청 알림">
      <div v-for="alert in visible" :key="alert.id" class="requestAlert" role="status">
        <strong>{{ alert.title }}</strong>
        <p class="requestAlertDetail">{{ alert.detail }}</p>
        <p v-if="alert.id.startsWith('new-') && alert.requesterName" class="requestAlertMeta">요청자: {{ alert.requesterName }}</p>
        <p v-if="alert.id.startsWith('new-') && requestTime(alert.createdAt)" class="requestAlertMeta">요청 일시: {{ requestTime(alert.createdAt) }}</p>
        <div class="requestAlertActions">
          <button type="button" :disabled="closing.includes(alert.id)" @click="dismiss(alert, true)">요청 보기</button>
          <button type="button" :disabled="closing.includes(alert.id)" @click="dismiss(alert, false)">닫기</button>
        </div>
      </div>
      <p v-if="alerts.length > visible.length" class="moreAlerts">외 {{ alerts.length - visible.length }}건의 알림</p>
    </aside>
  </Teleport>
</template>

<style scoped>
.requestAlerts{position:fixed;top:16px;right:16px;z-index:3000;width:min(350px,calc(100vw - 32px));display:grid;gap:8px;font-family:inherit}.requestAlert{padding:14px 16px;border:1px solid #e7b34d;border-radius:8px;background:#182331;color:#f3f7fb;box-shadow:0 8px 28px #0008}.requestAlert strong{display:block;font-size:14px}.requestAlert p{color:#c7d4e2;font-size:13px}.requestAlertDetail{margin:7px 0 10px}.requestAlertMeta{margin:3px 0}.requestAlertActions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}.requestAlertActions button{padding:6px 10px;border:1px solid #65758a;border-radius:5px;background:#25364a;color:#fff;font:inherit;font-size:12px;cursor:pointer}.requestAlertActions button:first-child{background:#dca928;border-color:#dca928;color:#111820;font-weight:700}.requestAlertActions button:disabled{opacity:.5;cursor:default}.moreAlerts{margin:0;padding:5px 10px;border-radius:5px;background:#182331;color:#c7d4e2;text-align:right;font-size:12px}
</style>
