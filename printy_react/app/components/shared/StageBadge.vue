<script setup lang="ts">
import type { MacroStage } from '~/types/domain'
const props = defineProps<{ stage: MacroStage; exception?: boolean }>()
const classes: Record<MacroStage,string> = { Quote:'status-blue',Artwork:'status-blue',Payment:'status-amber',Production:'status-blue','Quality Check':'status-amber',Delivery:'status-green' }
</script>
<template><span :class="['status',exception?'status-red':classes[stage]]">{{ stage }}<span v-if="exception" class="sr-only">, exception requires attention</span></span></template>
