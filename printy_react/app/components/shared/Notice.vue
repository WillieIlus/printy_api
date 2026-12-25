<script setup lang="ts">
import { Info } from 'lucide-vue-next'
defineProps<{title?:string;message:string;kind?:'info'|'warning'|'success'}>()
</script>
<template><aside :class="kind==='warning'?'border-[#ecd8b3] bg-[#fbf7ee] text-[#806b49]':kind==='success'?'border-[#cde0d6] bg-[#edf6f1] text-[#2e6b55]':'border-line bg-canvas text-muted'" class="flex gap-2.5 rounded-lg border p-3 text-xs leading-5"><Info :size="15" class="mt-0.5 shrink-0"/><p><strong v-if="title" class="font-semibold">{{ title }} </strong>{{ message }}</p></aside></template>
