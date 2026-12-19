<script setup lang="ts">
import { ArrowUpRight, Clock3, ChevronRight } from 'lucide-vue-next'
import type { Job } from '~/types/domain'
const props = defineProps<{ job: Job; compact?: boolean }>()
const store = usePrototypeStore()
const product = computed(() => store.data.products.find(p=>p.id===props.job.productId)?.name || 'Print order')
const buyer = computed(() => store.data.buyers.find(p=>p.id===props.job.buyerId)?.name || 'Buyer')
const manager = computed(() => store.data.managers.find(p=>p.id===props.job.managerId)?.name || 'Manager')
const due = computed(() => new Intl.DateTimeFormat('en-KE',{day:'numeric',month:'short'}).format(new Date(props.job.expectedDate)))
const displayStatus = computed(() => {
 if(store.role!=='buyer') return props.job.status
 if(props.job.detailState==='reassignment_required') return 'Your manager is arranging production'
 if(props.job.detailState==='delayed') return 'Your manager is coordinating a production update'
 if(props.job.detailState==='assigned') return 'Your manager is setting up production'
 if(props.job.detailState==='accepted') return 'Production is getting underway'
 if(props.job.detailState==='printing') return 'Printing is in progress'
 if(props.job.detailState==='finishing') return 'Finishing is in progress'
 if(props.job.detailState==='rework') return 'Corrective work is in progress'
 if(props.job.stage==='Quality Check'&&props.job.detailState==='failed') return 'Corrective work is needed before delivery'
 if(props.job.detailState==='delivery_failed') return 'Delivery needs to be rescheduled'
 if(props.job.detailState==='request_received') return 'Your manager is reviewing the request'
 return props.job.status
})
const nextStep = computed(() => {
 if(store.role!=='buyer'||props.job.actionOwner==='Buyer'||props.job.actionOwner==='None') return props.job.nextAction
 if(props.job.stage==='Artwork') return 'Your manager is reviewing the artwork'
 if(props.job.stage==='Production') return props.job.detailState==='delayed'?'Your manager is coordinating an updated plan':'Your manager is monitoring production'
 if(props.job.stage==='Quality Check') return 'Your manager is coordinating the quality check'
 if(props.job.stage==='Delivery') return 'Your manager is coordinating delivery'
 return 'Your manager is preparing the next step'
})
const ownerLabel = computed(() => store.role==='buyer'?(props.job.actionOwner==='Buyer'?'You':props.job.actionOwner==='None'?'No one':'Your Printy manager'):props.job.actionOwner)
</script>
<template>
 <NuxtLink :to="`/${store.role}/jobs/${job.id}`" class="group block border-b border-[#eee9e2] px-4 py-4 transition hover:bg-[#fbfaf7] last:border-b-0 sm:px-5">
  <div class="flex items-start justify-between gap-3">
   <div class="min-w-0 flex-1">
    <div class="flex flex-wrap items-center gap-x-2 gap-y-1"><span class="text-[11px] font-bold tracking-wide text-muted">{{ job.code }}</span><span class="text-line">·</span><span class="truncate font-semibold text-ink">{{ product }}</span><span class="text-xs text-muted">× {{ job.quantity.toLocaleString() }}</span></div>
    <p class="mt-1.5 truncate text-sm text-copy">{{ displayStatus }}</p>
    <p class="mt-1.5 text-xs text-muted">{{ ownerLabel }} to act <span class="mx-1 text-line">·</span>{{ nextStep }}</p>
   </div>
   <div class="flex shrink-0 flex-col items-end gap-2"><span v-if="store.followedJobIds.includes(job.id)" class="flex items-center gap-1 text-[9px] font-bold uppercase tracking-wider text-success"><span class="h-1.5 w-1.5 animate-pulse rounded-full bg-success"/> Following</span><StageBadge :stage="job.stage" :exception="job.exception" /><span class="flex items-center gap-1 text-[11px] text-muted"><Clock3 :size="12" /> {{ due }}</span></div>
  </div>
  <div class="mt-3 flex items-center justify-between border-t border-[#f1ede7] pt-2.5">
   <span class="truncate text-[11px] text-muted">{{ store.role==='buyer'?`Managed by ${manager}`:store.role==='printer'?'Production ticket':`For ${buyer}` }}</span>
   <span class="flex items-center gap-1 text-xs font-semibold text-action opacity-0 transition group-hover:opacity-100">Open <ArrowUpRight :size="14" /></span>
  </div>
 </NuxtLink>
</template>
