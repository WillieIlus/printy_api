<script setup lang="ts">
import { Bell, BriefcaseBusiness, ChevronDown, CircleDollarSign, ClipboardList, FileText, Home, Menu, MessageCircle, PackageCheck, Printer, RefreshCw, Settings2, ShieldCheck, UserRound, X, Sparkles } from 'lucide-vue-next'
import type { Role } from '~/types/domain'
const store = usePrototypeStore()
const auth = useAuthStore()
const route = useRoute()
const showDemo = ref(false)
const title = computed(() => ({ buyer: 'Your Printy workspace', manager: 'Manager workspace', printer: 'Production desk', admin: 'Operations overview' } as Record<Role, string>)[store.role])
const menus = computed(() => {
 const common = { buyer: [
  { label:'Overview', to:'/buyer', icon:Home },{ label:'My quotes', to:'/buyer/quotes', icon:FileText },{ label:'My jobs', to:'/buyer/jobs', icon:BriefcaseBusiness },{ label:'Messages', to:'/buyer/messages', icon:MessageCircle },{ label:'Notifications', to:'/buyer/notifications', icon:Bell },
 ], manager: [
  { label:'Work queue', to:'/manager', icon:Home },{ label:'Quote requests', to:'/manager/quotes', icon:FileText },{ label:'Managed jobs', to:'/manager/jobs', icon:BriefcaseBusiness },{ label:'Clients', to:'/manager/clients', icon:ClipboardList },{ label:'Earnings', to:'/manager/earnings', icon:CircleDollarSign },{ label:'Messages', to:'/manager/messages', icon:MessageCircle },
 ], printer: [
  { label:'Production queue', to:'/printer', icon:Home },{ label:'Assigned jobs', to:'/printer/jobs', icon:PackageCheck },{ label:'Notifications', to:'/printer/notifications', icon:Bell },
 ], admin: [
  { label:'Operations desk', to:'/admin', icon:Home },{ label:'Users', to:'/admin/users', icon:ClipboardList },{ label:'Managers', to:'/admin/managers', icon:UserRound },{ label:'Printers', to:'/admin/printers', icon:Printer },{ label:'Quotes', to:'/admin/quotes', icon:FileText },{ label:'Jobs', to:'/admin/jobs', icon:BriefcaseBusiness },{ label:'Payments', to:'/admin/payments', icon:ShieldCheck },{ label:'Exceptions', to:'/admin/exceptions', icon:Bell },
 ] } as Record<Role, {label:string;to:string;icon:unknown}[]>
 return common[store.role]
})
const roleHome = computed(() => `/${store.role}`)
function switchRole(event: Event) {
 const role = (event.target as HTMLSelectElement).value as Role
 auth.switchDemoRole(role)
 navigateTo(`/${role}`)
}
function loadScenario(event: Event) {
 const id = (event.target as HTMLSelectElement).value
 store.loadScenario(id)
 navigateTo(`/${store.role}/jobs/${store.selectedJobId}`)
 showDemo.value = false
}
const isActive = (to: string) => route.path === to || (to !== roleHome.value && route.path.startsWith(`${to}/`))
</script>
<template>
 <ToastHost />
 <div class="workspace-grid">
  <div v-if="store.mobileNavOpen" class="fixed inset-0 z-40 bg-ink/30 lg:hidden" @click="store.mobileNavOpen=false" />
  <aside :class="['fixed inset-y-0 left-0 z-50 flex w-[268px] flex-col border-r border-line bg-ink px-4 py-5 text-white transition-transform lg:sticky lg:top-0 lg:z-20 lg:h-screen lg:w-auto lg:translate-x-0',store.mobileNavOpen?'translate-x-0':'-translate-x-full']">
   <div class="flex items-center justify-between px-2">
    <NuxtLink :to="roleHome" class="flex items-center gap-2.5" aria-label="Printy workspace home"><span class="flex h-8 w-8 items-center justify-center rounded-lg bg-action text-[15px] font-black text-white">P</span><span class="text-[17px] font-extrabold tracking-[.08em]">PRINTY</span></NuxtLink>
    <button class="rounded-md p-2 text-white/70 hover:bg-white/10 lg:hidden" aria-label="Close navigation" @click="store.mobileNavOpen=false"><X :size="18" /></button>
   </div>
   <div class="mx-2 mt-8 rounded-lg border border-white/10 bg-white/[.06] p-3">
    <p class="text-[10px] font-bold uppercase tracking-[.14em] text-white/45">Workspace</p>
    <p class="mt-1 text-sm font-semibold">{{ title }}</p>
    <p class="mt-1 text-xs text-white/55">{{ store.currentUser?.name }}</p>
   </div>
   <nav class="mt-7 space-y-1" aria-label="Main navigation">
    <p class="px-3 pb-2 text-[10px] font-bold uppercase tracking-[.14em] text-white/40">Work</p>
    <NuxtLink v-for="item in menus" :key="item.to" :to="item.to" :class="['group flex min-h-[42px] items-center gap-3 rounded-lg px-3 text-[13px] font-medium transition',isActive(item.to)?'bg-white/10 text-white':'text-white/65 hover:bg-white/[.06] hover:text-white']" @click="store.mobileNavOpen=false">
     <component :is="item.icon" :size="17" :stroke-width="1.8" :class="isActive(item.to)?'text-[#f2a188]':'text-white/50 group-hover:text-white/80'" /><span>{{ item.label }}</span>
     <span v-if="item.label==='Notifications' && store.notificationsForRole.some(n=>!n.read)" class="ml-auto h-2 w-2 rounded-full bg-action" />
    </NuxtLink>
   </nav>
   <div class="mt-auto space-y-1 border-t border-white/10 pt-4">
    <NuxtLink :to="`${roleHome}/settings`" class="flex min-h-[42px] items-center gap-3 rounded-lg px-3 text-[13px] text-white/60 hover:bg-white/[.06]"><Settings2 :size="17" /> Settings</NuxtLink>
    <NuxtLink to="/" class="flex min-h-[42px] items-center gap-3 rounded-lg px-3 text-[13px] text-white/60 hover:bg-white/[.06]">← <span>Printy home</span></NuxtLink>
    <p class="px-3 pt-3 text-[10px] leading-4 text-white/35">Independent prototype · All records are fictional</p>
   </div>
  </aside>
  <div class="min-w-0">
   <header class="sticky top-0 z-30 flex h-[68px] items-center justify-between border-b border-line bg-canvas/95 px-4 backdrop-blur-sm sm:px-7">
    <div class="flex items-center gap-3">
     <button class="rounded-md p-2 text-ink hover:bg-white lg:hidden" aria-label="Open navigation" @click="store.mobileNavOpen=true"><Menu :size="20" /></button>
     <div class="hidden text-xs text-muted sm:block"><span>Printy</span><span class="mx-2 text-line">/</span><span class="font-semibold text-copy">{{ title }}</span></div>
     <span class="rounded-full border border-[#ead0c5] bg-[#fbefe9] px-2.5 py-1 text-[10px] font-bold uppercase tracking-[.08em] text-[#a6533d]">Demo</span>
    </div>
    <div class="flex items-center gap-2 sm:gap-3">
     <div class="relative">
      <button class="btn btn-quiet min-h-9 px-2.5 text-xs" @click="showDemo=!showDemo"><Sparkles :size="15" /> <span class="hidden sm:inline">Demo controls</span><ChevronDown :size="14" /></button>
      <div v-if="showDemo" class="absolute right-0 top-11 z-50 w-[min(340px,calc(100vw-28px))] rounded-xl border border-line bg-surface p-4 shadow-xl">
       <div class="flex items-start justify-between"><div><p class="font-semibold text-ink">Demonstration tools</p><p class="mt-1 text-xs leading-5 text-muted">Local scenario data only. No real service calls.</p></div><button class="p-1 text-muted" aria-label="Close demo controls" @click="showDemo=false"><X :size="16" /></button></div>
       <label class="label mt-4" for="scenario-select">Load a scenario</label>
       <select id="scenario-select" class="field text-sm" :value="store.selectedScenario" @change="loadScenario"><option v-for="scenario in store.data.scenarioPresets" :key="scenario.id" :value="scenario.id">{{ scenario.name }}</option></select>
       <button class="btn btn-secondary mt-3 w-full text-xs" @click="store.resetDemo(); showDemo=false"><RefreshCw :size="14" /> Reset demo data</button>
       <p v-if="store.activeScenario" class="mt-3 rounded-lg bg-canvas p-3 text-xs leading-5 text-muted">{{ store.activeScenario.description }}</p>
      </div>
     </div>
     <label class="sr-only" for="role-switch">Switch demo role</label>
     <select id="role-switch" class="field h-9 min-h-9 w-[110px] py-1 text-xs sm:w-[145px]" :value="store.role" @change="switchRole"><option value="buyer">Buyer view</option><option value="manager">Manager view</option><option value="printer">Printer view</option><option value="admin">Admin view</option></select>
     <NuxtLink :to="`/${store.role}/notifications`" class="relative rounded-lg p-2 text-muted hover:bg-white hover:text-ink" aria-label="Notifications"><Bell :size="18" /><span v-if="store.notificationsForRole.some(n=>!n.read)" class="absolute right-1.5 top-1.5 h-2 w-2 rounded-full border border-canvas bg-action" /></NuxtLink>
     <div class="hidden h-8 w-8 items-center justify-center rounded-full bg-[#e6e0d7] text-[11px] font-bold text-ink sm:flex">{{ store.currentUser?.initials }}</div>
    </div>
   </header>
   <main class="mx-auto w-full max-w-[1440px] px-4 py-6 sm:px-7 sm:py-8 lg:px-9">
    <div v-if="store.toast" role="status" class="mb-5 flex items-start justify-between gap-3 rounded-lg border border-[#cde0d6] bg-[#edf6f1] px-4 py-3 text-sm text-[#2e6b55]"><span>{{ store.toast }}</span><button class="font-bold" aria-label="Dismiss" @click="store.toast=''">×</button></div>
    <div v-if="store.error" role="alert" class="mb-5 flex items-start justify-between gap-3 rounded-lg border border-[#e8caca] bg-[#fcf1f0] px-4 py-3 text-sm text-danger"><span>{{ store.error }}</span><button class="font-bold" aria-label="Dismiss error" @click="store.error=''">×</button></div>
    <slot />
   </main>
  </div>
 </div>
</template>
