import { defineStore } from 'pinia'
import { usePrototypeStore } from '~/stores/prototype'

/** Scoped job selectors and lifecycle actions; all records remain in the shared core store. */
export const useJobsStore = defineStore('jobs-domain', () => {
  const core = usePrototypeStore()
  const jobs = computed(() => core.visibleJobs)
  const findVisible = (id: string) => core.resolveJob(id)
  const perform = (jobId: string, action: string, payload?: { total?: number; note?: string; phone?: string }) => core.runAction(jobId, action, payload)
  const toggleFollow = (jobId: string) => core.toggleJobFollow(jobId)
  return { jobs, findVisible, perform, toggleFollow }
})
