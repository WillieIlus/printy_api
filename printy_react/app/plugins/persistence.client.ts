import { usePrototypeStore } from '~/stores/prototype'

export default defineNuxtPlugin(() => {
  const store = usePrototypeStore()
  store.hydrate()

  // Same-browser tabs can demonstrate cross-role updates without a backend.
  // Keep each tab's selected demo role while refreshing the shared mock records.
  const refreshSharedRecords = () => store.hydrate(true)
  window.addEventListener('storage', (event) => {
    if (event.key === 'printy-prototype-state-v1') refreshSharedRecords()
  })
  if ('BroadcastChannel' in window) {
    const channel = new BroadcastChannel('printy-prototype-live-follow')
    window.addEventListener('printy-prototype-saved', () => channel.postMessage({ type: 'records-updated' }))
    channel.addEventListener('message', (event: MessageEvent<{ type: string }>) => {
      if (event.data?.type === 'records-updated') refreshSharedRecords()
    })
  }
})
