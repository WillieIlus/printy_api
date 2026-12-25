<script setup lang="ts">
import { AlertTriangle, X } from 'lucide-vue-next'
const props=defineProps<{open:boolean;title:string;description:string;confirmLabel?:string}>()
const emit=defineEmits<{confirm:[];cancel:[]}>()
const button=ref<HTMLButtonElement>()
watch(()=>props.open,async value=>{if(value){await nextTick();button.value?.focus()}})
function keydown(event:KeyboardEvent){if(event.key==='Escape'&&props.open)emit('cancel')}
onMounted(()=>window.addEventListener('keydown',keydown))
onBeforeUnmount(()=>window.removeEventListener('keydown',keydown))
</script>
<template><Teleport to="body"><div v-if="open" class="fixed inset-0 z-[100] flex items-center justify-center bg-ink/45 p-4" @click.self="emit('cancel')"><section role="alertdialog" aria-modal="true" aria-labelledby="confirm-title" aria-describedby="confirm-description" class="w-full max-w-[430px] rounded-xl border border-line bg-surface p-5 shadow-2xl sm:p-6"><div class="flex items-start gap-3"><span class="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[#f7e9e7] text-danger"><AlertTriangle :size="18"/></span><div class="min-w-0 flex-1"><h2 id="confirm-title" class="text-lg font-bold text-ink">{{ title }}</h2><p id="confirm-description" class="mt-2 text-sm leading-6 text-muted">{{ description }}</p></div><button class="rounded-md p-1 text-muted hover:bg-canvas" aria-label="Close confirmation" @click="emit('cancel')"><X :size="16"/></button></div><div class="mt-5 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end"><button class="btn btn-secondary" @click="emit('cancel')">Go back</button><button ref="button" class="btn btn-danger" @click="emit('confirm')">{{ confirmLabel||'Confirm' }}</button></div></section></div></Teleport></template>
