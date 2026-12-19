import type { Role } from '~/types/domain'

export default defineNuxtRouteMiddleware((to) => {
  const segment = to.path.split('/')[1]
  if (!segment || !['buyer','manager','printer','admin'].includes(segment)) return
  const store = usePrototypeStore()
  const role = segment as Role
  const requestedUserId = typeof to.query.demoUserId === 'string' ? to.query.demoUserId : ''
  const requestedUser = requestedUserId ? store.data.users.find(user => user.id === requestedUserId && user.role === role) : undefined
  if (requestedUser) {
    if (store.role !== role || store.currentUserId !== requestedUser.id) store.setRole(role, requestedUser.id)
    return
  }
  if (store.role !== role) store.setRole(role)
})
