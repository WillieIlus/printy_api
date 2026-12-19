import { defineStore } from 'pinia'
import { usePrototypeStore } from '~/stores/prototype'

export const usePaymentsStore = defineStore('payments-domain', () => {
  const core = usePrototypeStore()
  const forJob = (jobId: string) => core.data.payments.find(payment => payment.jobId === jobId)
  const simulate = (jobId: string, action: string, payload?: { phone?: string }) => core.runAction(jobId, action, payload)
  return { forJob, simulate }
})
