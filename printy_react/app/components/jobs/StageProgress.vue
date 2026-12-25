<script setup lang="ts">
import { Check } from 'lucide-vue-next'
import type { MacroStage } from '~/types/domain'
import { MACRO_STAGES } from '~/utils/lifecycle'
const props = defineProps<{ current: MacroStage; failed?: boolean }>()
const stages = MACRO_STAGES
const active = computed(() => stages.indexOf(props.current))
</script>
<template>
 <div class="w-full overflow-x-auto pb-1" aria-label="Six-stage job progress">
  <ol class="flex min-w-[590px] items-start">
   <li v-for="(item,index) in stages" :key="item" class="relative flex flex-1 flex-col items-center text-center">
    <div v-if="index<stages.length-1" :class="['absolute left-1/2 top-[15px] h-[2px] w-full', index<active?'bg-success':'bg-[#e7e2da]']" />
    <div :class="['relative z-10 flex h-[31px] w-[31px] items-center justify-center rounded-full border text-xs font-bold', index<active?'border-success bg-success text-white': index===active?(failed?'border-danger bg-danger text-white':'border-ink bg-ink text-white'):'border-[#ddd7ce] bg-surface text-[#8d918f]']">
     <Check v-if="index<active" :size="15" :stroke-width="2.5" /><span v-else>{{ index+1 }}</span>
    </div>
    <span :class="['mt-2 text-[11px] font-semibold',index===active?'text-ink':'text-muted']">{{ item }}</span>
   </li>
  </ol>
 </div>
</template>
