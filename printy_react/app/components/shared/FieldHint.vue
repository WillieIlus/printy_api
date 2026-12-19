<script setup lang="ts">
defineProps<{hint?:string;error?:string;id?:string}>()
</script>
<template><p v-if="error" :id="id" role="alert" class="mt-1.5 flex items-start gap-1.5 text-xs leading-5 text-danger"><span aria-hidden="true">•</span><span>{{ error }}</span></p><p v-else-if="hint" :id="id" class="mt-1.5 text-xs leading-5 text-muted">{{ hint }}</p></template>
