<script setup lang="ts">
import { Check, CircleAlert, X } from 'lucide-vue-next'
const store=usePrototypeStore()
const alert=ref<HTMLDivElement>()
watch(()=>[store.toast,store.error],async()=>{if(store.toast||store.error){await nextTick();alert.value?.focus()}})
const kind=computed(()=>store.error?'error':'success')
</script>
<template><div v-if="store.toast||store.error" class="fixed inset-x-0 bottom-3 z-[90] mx-auto w-[calc(100%-1.5rem)] max-w-[440px] sm:bottom-5" aria-live="assertive" aria-atomic="true"><div ref="alert" tabindex="-1" :role="kind==='error'?'alert':'status'" class="flex items-start gap-3 rounded-xl border border-line bg-surface p-4 shadow-[0_12px_42px_rgba(23,43,54,.18)] outline-none"><span :class="kind==='error'?'bg-[#f7e9e7] text-danger':'bg-[#e8f3eb] text-success'" class="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg"><CircleAlert v-if="kind==='error'" :size="17"/><Check v-else :size="17"/></span><p class="flex-1 text-sm leading-5 text-ink">{{ store.error||store.toast }}</p><button class="rounded-md p-1 text-muted hover:bg-canvas" aria-label="Dismiss message" @click="store.error='';store.toast=''"><X :size="16"/></button></div></div></template>
