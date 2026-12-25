import { defineStore } from 'pinia'
import { usePrototypeStore } from '~/stores/prototype'

export const useNotificationsStore = defineStore('notifications-domain', () => {
  const core = usePrototypeStore()
  const items = computed(() => core.notificationsForRole)
  const unreadCount = computed(() => items.value.filter(item => !item.read).length)
  const markRead = (id: string) => core.markRead(id)
  return { items, unreadCount, markRead }
})
