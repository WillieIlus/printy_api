<script setup lang="ts">
import { ArrowLeft, ArrowRight, ShieldAlert, Sparkles } from 'lucide-vue-next'
import type { Role } from '~/types/domain'
const store = usePrototypeStore()
const role = ref<Role>('buyer')
const account = ref('buyer-2')
const accounts = computed(() => store.data.users.filter(user => user.role === role.value))
const workspacePath = computed(() => `/${role.value}?demoUserId=${encodeURIComponent(account.value)}`)
watch(role, value => { account.value = value==='buyer'?'buyer-2':value==='manager'?'user-m1':value==='printer'?'user-p1':'user-admin' })
</script>
<template>
 <div class="flex min-h-screen items-center justify-center bg-canvas px-4 py-10">
  <div class="grid w-full max-w-[960px] overflow-hidden rounded-2xl border border-line bg-surface shadow-[0_20px_60px_rgba(23,43,54,.08)] md:grid-cols-[.9fr_1.1fr]">
   <div class="hidden flex-col justify-between bg-ink p-9 text-white md:flex"><NuxtLink to="/" class="flex items-center gap-2"><span class="flex h-8 w-8 items-center justify-center rounded-lg bg-action font-black">P</span><span class="font-extrabold tracking-[.1em]">PRINTY</span></NuxtLink><div><span class="rounded-full border border-white/20 px-3 py-1 text-[10px] font-bold uppercase tracking-[.14em] text-white/60">Product prototype</span><h1 class="mt-6 text-4xl font-semibold leading-tight tracking-[-.06em]">Every role.<br>One shared<br>operational picture.</h1><p class="mt-4 max-w-sm text-sm leading-6 text-white/60">Explore the buyer, manager, printer and operations views using fictional data.</p></div><p class="text-xs text-white/40">Independent demonstration · no production services</p></div>
   <div class="p-6 sm:p-9"><NuxtLink to="/" class="inline-flex items-center gap-2 text-xs font-semibold text-muted hover:text-ink"><ArrowLeft :size="14" /> Back to Printy</NuxtLink><div class="mt-7 flex h-10 w-10 items-center justify-center rounded-xl bg-[#f8eee7] text-action"><Sparkles :size="18" /></div><p class="kicker mt-5">Choose a demo view</p><h2 class="mt-2 text-2xl font-semibold tracking-[-.04em] text-ink">Explore the Printy workspace</h2><p class="mt-2 text-sm leading-6 text-muted">No password or real account is needed. This role switcher is a local prototype control, not production authentication.</p>
    <div class="mt-6 grid grid-cols-2 gap-2"><button v-for="option in (['buyer','manager','printer','admin'] as Role[])" :key="option" :class="['rounded-lg border p-3 text-left transition',role===option?'border-ink bg-[#f3f1eb]':'border-line hover:bg-canvas']" @click="role=option"><span class="block text-sm font-semibold capitalize text-ink">{{ option==='admin'?'Administrator':option }}</span><span class="mt-1 block text-[11px] text-muted">{{ {buyer:'Quotes and print orders',manager:'Client and job coordination',printer:'Production ticket desk',admin:'Operational oversight'}[option] }}</span></button></div>
    <label class="label mt-5" for="demo-account">Choose a fictional demo account</label><select id="demo-account" v-model="account" class="field"><option v-for="user in accounts" :key="user.id" :value="user.id">{{ user.name }} · {{ user.email }}</option></select>
    <div class="mt-4 flex gap-2 rounded-lg border border-[#e8dfd0] bg-[#fbf7ee] p-3 text-xs leading-5 text-[#806b49]"><ShieldAlert :size="16" class="mt-0.5 shrink-0" /><p>All actions are simulated. Do not enter real customer, payment, or account information.</p></div>
    <NuxtLink :to="workspacePath" class="btn btn-primary mt-6 w-full">Open {{ role==='admin'?'administrator':role }} workspace <ArrowRight :size="16" /></NuxtLink>
    <div class="mt-5 flex justify-center gap-4 text-xs"><NuxtLink to="/auth/sign-in" class="text-muted underline">Sign in</NuxtLink><NuxtLink to="/auth/sign-up" class="text-muted underline">Create demo profile</NuxtLink></div>
   </div>
  </div>
 </div>
</template>
