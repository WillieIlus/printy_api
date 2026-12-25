import { defineStore } from 'pinia'
import { usePrototypeStore } from '~/stores/prototype'

export const useQuotesStore = defineStore('quotes-domain', () => {
  const core = usePrototypeStore()
  const quotes = computed(() => core.visibleQuotes)
  const findVisible = (id: string) => core.resolveQuote(id)
  const createRequest = core.submitQuoteRequest
  const chooseShop = core.selectShopForQuote
  return { quotes, findVisible, createRequest, chooseShop }
})
