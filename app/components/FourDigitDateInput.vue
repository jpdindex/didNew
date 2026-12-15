<script setup lang="ts">
const props = defineProps<{ modelValue: string; required?: boolean; disabled?: boolean; max?: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()
const pickerRef = ref<HTMLInputElement | null>(null)

function formatDate(value: string) {
  const digits = value.replace(/\D/g, '').slice(0, 8)
  if (digits.length <= 4) return digits
  if (digits.length <= 6) return `${digits.slice(0, 4)}-${digits.slice(4)}`
  return `${digits.slice(0, 4)}-${digits.slice(4, 6)}-${digits.slice(6)}`
}

function inputDate(event: Event) {
  const input = event.target as HTMLInputElement
  const formatted = formatDate(input.value)
  input.value = formatted
  emit('update:modelValue', formatted)
}

function keydown(event: KeyboardEvent) {
  const input = event.target as HTMLInputElement
  if (event.key !== 'Backspace' || input.selectionStart !== input.value.length || input.selectionEnd !== input.value.length || !input.value.endsWith('-')) return
  event.preventDefault()
  const value = input.value.slice(0, -1)
  input.value = value
  emit('update:modelValue', value)
}

function openPicker() {
  if (props.disabled) return
  const picker = pickerRef.value
  if (picker?.showPicker) picker.showPicker()
  else picker?.click()
}

function pickDate(event: Event) {
  const value = (event.target as HTMLInputElement).value
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) emit('update:modelValue', value)
}
</script>

<template>
  <div class="dateInput">
    <input :value="modelValue" :disabled="disabled" :required="required" inputmode="numeric" maxlength="10"
      pattern="[0-9]{4}-[0-9]{2}-[0-9]{2}" placeholder="YYYY-MM-DD" @input="inputDate" @keydown="keydown">
    <button type="button" :disabled="disabled" aria-label="달력에서 날짜 선택" @click="openPicker">
      <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
        <rect x="3" y="5" width="18" height="16" rx="2" /><path d="M7 3v4M17 3v4M3 10h18" />
      </svg>
    </button>
    <input ref="pickerRef" class="picker" type="date" tabindex="-1" aria-hidden="true" :disabled="disabled"
      :value="/^\d{4}-\d{2}-\d{2}$/.test(modelValue) ? modelValue : ''" :max="max || '9999-12-31'" @change="pickDate">
  </div>
</template>

<style scoped>
.dateInput{position:relative;width:100%}
.dateInput>input:not(.picker){box-sizing:border-box;width:100%;min-height:43px;padding:8px 42px 8px 10px;border:1px solid #384659;border-radius:6px;background:#111820;color:#eef4fa;font:inherit}
.dateInput>button{position:absolute;top:0;right:0;display:grid;place-items:center;width:40px;height:100%;border:0;background:transparent;color:#eef4fa;cursor:pointer}
.dateInput>button:disabled{cursor:not-allowed}.picker{position:absolute;right:0;bottom:0;width:1px;height:1px;opacity:0;pointer-events:none}
</style>
