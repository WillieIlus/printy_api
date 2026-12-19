<script setup lang="ts">
import { isPrivatePath, pageTitle } from '~/utils/page-meta'
const route=useRoute()
const store=usePrototypeStore()
useHead(()=>({title:`${pageTitle(route.path)} · Printy`,meta:[{name:'robots',content:isPrivatePath(route.path)?'noindex,nofollow':'index,follow'}]}))
watch(()=>route.path,()=>{store.error='';store.toast=''})
</script>
<template>
  <NuxtLayout><NuxtPage /></NuxtLayout>
</template>
