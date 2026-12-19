import { defineStore } from 'pinia'
import { usePrototypeStore } from '~/stores/prototype'
import type { Role } from '~/types/domain'

/** Role/session facade over the single persisted prototype state. */
export const useAuthStore = defineStore('auth-domain', () => {
  const core = usePrototypeStore()
  const role = computed(() => core.role)
  const user = computed(() => core.currentUser)
  const switchDemoRole = (next: Role, userId?: string) => core.setRole(next, userId)
  const registerBuyer = core.registerBuyer
  return { role, user, switchDemoRole, registerBuyer }
})
