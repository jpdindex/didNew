<script setup lang="ts">
type Option = { value: string; label: string; search?: string }

const props = defineProps<{
  modelValue: string
  options: Option[]
  placeholder: string
  disabled?: boolean
  required?: boolean
  exactMatch?: boolean
}>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const inputRef = ref<HTMLInputElement | null>(null)
const query = ref('')
const open = ref(false)
const activeIndex = ref(0)

function normalize(value: string) {
  return value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').normalize('NFC').toLowerCase().replace(/[^a-z0-9가-힣]/g, '')
}

function displayValue(value: string) {
  return props.options.find(option => option.value === value)?.label || value
}

const results = computed(() => {
  const term = normalize(query.value)
  if (props.exactMatch && term) return props.options.filter(option => normalize(option.value) === term)
  return term ? props.options.filter(option => [option.label, option.value, option.search || ''].some(value => normalize(value).includes(term))) : props.options
})

watch([() => props.modelValue, () => props.options], ([value]) => {
  if (!open.value) query.value = displayValue(value || '')
}, { immediate: true })

function focusInput() {
  if (props.disabled) return
  open.value = true
  activeIndex.value = 0
  nextTick(() => inputRef.value?.select())
}

function inputQuery(event: Event) {
  query.value = (event.target as HTMLInputElement).value
  emit('update:modelValue', '')
  open.value = true
  activeIndex.value = 0
}

function selectOption(option: Option) {
  emit('update:modelValue', option.value)
  query.value = option.label
  open.value = false
}

function closeAndNormalize() {
  if (!open.value) return
  const term = normalize(query.value)
  const exact = props.options.find(option => [option.label, option.value, option.search || ''].some(value => normalize(value) === term))
  if (exact) selectOption(exact)
  else query.value = displayValue(props.modelValue || '')
  open.value = false
}

function keydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (!open.value && event.key !== 'Escape') open.value = true
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    activeIndex.value = Math.min(activeIndex.value + 1, Math.max(results.value.length - 1, 0))
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    activeIndex.value = Math.max(activeIndex.value - 1, 0)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const option = results.value[activeIndex.value]
    if (option) selectOption(option)
  } else if (event.key === 'Escape') {
    open.value = false
    query.value = displayValue(props.modelValue || '')
    inputRef.value?.blur()
  }
}
</script>

<template>
  <div class="searchSelect">
    <input ref="inputRef" :value="query" :disabled="disabled" :required="required" :placeholder="placeholder"
      autocomplete="off" @focus="focusInput" @input="inputQuery" @keydown="keydown" @blur="closeAndNormalize">
    <div v-if="open && !disabled" class="optionMenu">
      <button v-for="(option, index) in results" :key="option.value" type="button"
        :class="{ active: index === activeIndex }" @pointerdown.prevent="selectOption(option)">
        <span>{{ option.label }}</span><small v-if="option.search">{{ option.search }}</small>
      </button>
      <div v-if="!results.length" class="empty">검색 결과가 없습니다.</div>
    </div>
  </div>
</template>

<style scoped>
.searchSelect{position:relative;width:100%}
.searchSelect>input{box-sizing:border-box;width:100%;min-height:43px;padding:8px;border:1px solid #384659;border-radius:6px;background:#111820;color:#eef4fa;font:inherit}
.optionMenu{position:absolute;z-index:50;top:calc(100% + 3px);left:0;right:0;max-height:230px;overflow-y:auto;border:1px solid #596474;border-radius:5px;background:#202b38;box-shadow:0 12px 28px #0008}
.optionMenu button{display:flex;justify-content:space-between;gap:10px;align-items:center;width:100%;min-height:38px;padding:8px 10px;border:0;border-top:1px solid #ffffff12;background:transparent;color:#fff;text-align:left;cursor:pointer}
.optionMenu button:first-child{border-top:0}.optionMenu button:hover,.optionMenu button.active{background:#286fd1}
.optionMenu small{color:#f0b429}.optionMenu button:hover small,.optionMenu button.active small{color:#fff}
.empty{padding:12px;color:#aab3be;text-align:center}
</style>
