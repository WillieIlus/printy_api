import { defineStore } from 'pinia'
import seed from '~/data/mock-data.json'
import type { Dataset, Job, Quote, Role } from '~/types/domain'
import { simulateAction } from '~/services/mock/workflow'

const copySeed = (): Dataset => JSON.parse(JSON.stringify(seed)) as Dataset
export const usePrototypeStore = defineStore('printy-prototype', {
  state: () => ({
    data: copySeed() as Dataset,
    role: 'buyer' as Role,
    currentUserId: 'buyer-2',
    selectedScenario: 'successful-order',
    selectedJobId: 'job-18',
    followedJobIds: [] as string[],
    toast: '',
    error: '',
    busy: false,
    mobileNavOpen: false,
  }),
  getters: {
    currentUser(state) { return state.data.users.find(person => person.id === state.currentUserId) || state.data.users[0] },
    roleLabel(state) { return ({ buyer: 'Buyer', manager: 'Manager', printer: 'Printer', admin: 'Administrator' } as Record<Role, string>)[state.role] },
    visibleJobs(state): Job[] {
      if (state.role === 'admin') return state.data.jobs
      if (state.role === 'buyer') return state.data.jobs.filter(job => job.buyerId === state.currentUserId).map(job => { const { printerId: _printer, shopId: _shop, ...safe } = job; return safe as Job })
      if (state.role === 'manager') { const managerId = `manager-${Math.max(1, Number(state.currentUserId.replace('user-m', '')) || 1)}`; return state.data.jobs.filter(job => job.managerId === managerId) }
      const pid = `printer-${Math.max(1, Number(state.currentUserId.replace('user-p', '')) || 1)}`
      return state.data.jobs.filter(job => job.printerId === pid)
    },
    visibleQuotes(state): Quote[] {
      let quotes: Quote[]
      if (state.role === 'admin') quotes = state.data.quotes
      else if (state.role === 'buyer') quotes = state.data.quotes.filter(quote => quote.buyerId === state.currentUserId)
      else if (state.role === 'manager') { const managerId = `manager-${Math.max(1, Number(state.currentUserId.replace('user-m', '')) || 1)}`; quotes = state.data.quotes.filter(quote => quote.managerId === managerId) }
      else return []
      if (state.role !== 'buyer') return quotes
      return quotes.map(({ internal: _internal, ...quote }) => quote as Quote)
    },
    notificationsForRole(state) {
      const userId = state.role === 'buyer' ? state.currentUserId : state.role === 'manager' ? `manager-${Math.max(1, Number(state.currentUserId.replace('user-m', '')) || 1)}` : state.role === 'printer' ? `printer-${Math.max(1, Number(state.currentUserId.replace('user-p', '')) || 1)}` : 'user-admin'
      const items = state.data.notifications.filter(item => state.role === 'admin' || item.userId === userId)
      if (state.role !== 'buyer') return items
      return items.map(item => {
        const job = state.data.jobs.find(record => record.id === item.jobId)
        if (!job) return item
        if (job.detailState === 'reassignment_required') return { ...item, title: 'Production plan update', message: 'Your manager is arranging a suitable production option.' }
        if (job.detailState === 'delayed') return { ...item, title: 'Production update', message: 'Your manager is coordinating an updated production plan.' }
        if (job.stage === 'Quality Check' && job.detailState === 'failed') return { ...item, title: 'Corrective work needed', message: 'Delivery is blocked while the manager arranges corrective work.' }
        if (job.detailState === 'delivery_failed') return { ...item, title: 'Delivery needs rescheduling', message: 'Your manager will coordinate another handover attempt.' }
        return item
      })
    },
    activeScenario(state) { return state.data.scenarioPresets.find(item => item.id === state.selectedScenario) },
  },
  actions: {
    setRole(role: Role, id?: string) {
      this.role = role
      const selectedJob = this.data.jobs.find(job => job.id === this.selectedJobId)
      const defaults: Record<Role, string> = {
        buyer: selectedJob?.buyerId || 'buyer-2',
        manager: selectedJob ? `user-m${selectedJob.managerId.replace('manager-', '')}` : 'user-m1',
        printer: selectedJob?.printerId ? `user-p${selectedJob.printerId.replace('printer-', '')}` : 'user-p1',
        admin: 'user-admin',
      }
      this.currentUserId = id || defaults[role]
      this.mobileNavOpen = false
      this.persist()
    },
    resolveJob(id: string): Job | undefined {
      const job = this.visibleJobs.find(item => item.id === id)
      if (!job) return undefined
      if (this.role !== 'buyer') return job
      const { printerId: _printerId, shopId: _shopId, ...buyerJob } = job
      return buyerJob as Job
    },
    resolveQuote(id: string): Quote | undefined {
      const quote = this.visibleQuotes.find(item => item.id === id)
      if (!quote) return undefined
      if (this.role === 'buyer') { const { internal: _private, ...customerQuote } = quote as Quote; return customerQuote as Quote }
      return quote
    },
    async runAction(jobId: string, action: string, payload?: { total?: number; note?: string; phone?: string }) {
      if (this.busy) return
      this.busy = true; this.error = ''; this.toast = ''
      try { this.toast = await simulateAction(this.data, this.role, jobId, action, payload) }
      catch (error) { this.error = error instanceof Error ? error.message : 'The action could not be completed.' }
      finally { this.busy = false; this.persist() }
    },
    selectShopForQuote(quoteId: string, shopId: string) {
      if (this.role !== 'manager') { this.error = 'Only the assigned manager can select an internal production partner.'; return }
      const quote = this.data.quotes.find(item => item.id === quoteId); const shop = this.data.printShops.find(item => item.id === shopId)
      const job = quote ? this.data.jobs.find(item => item.id === quote.jobId) : undefined
      if (!quote || !shop || !job || !(['Quote'].includes(job.stage) || (job.stage === 'Production' && !job.printerId))) { this.error = 'Choose a listed print partner before sending a production assignment.'; return }
      quote.internal.shopId = shopId; quote.internal.productionCost = Math.round(quote.total * 0.62); quote.internal.managerMarkup = Math.round(quote.total * 0.2); quote.internal.printyFee = Math.round(quote.total * 0.04); this.toast = `${shop.name} selected for internal coordination.`; this.persist()
    },
    submitQuoteRequest(input: { productId: string; quantity: number; managerId: string; deliveryLocation: string; notes: string; specifications?: Record<string,string> }) {
      if (this.role !== 'buyer') { this.error = 'Only a buyer can submit a quote request.'; return '' }
      if (this.busy) return ''
      this.busy = true
      const product = this.data.products.find(item => item.id === input.productId)
      if (!product || input.quantity < 1 || !input.managerId || !input.deliveryLocation.trim()) { this.busy = false; this.error = 'Please complete the product, quantity, manager, and delivery location.'; return '' }
      const id = `request-new-${Date.now()}`; const jobId = `job-new-${Date.now()}`; const quoteId = `quote-new-${Date.now()}`
      const user = this.currentUser; const manager = this.data.managers.find(item => item.id === input.managerId)
      if (!user || !manager) { this.busy = false; this.error = 'Choose a valid demo account and manager.'; return '' }
      const specs = { size: 'A5', stock: '150gsm silk', colour: 'Full colour, both sides', finishing: 'Trimmed', ...(input.specifications || {}) }
      this.data.quoteRequests.unshift({ id, reference: `PR-${String(Date.now()).slice(-4)}`, buyerId: this.currentUserId, managerId: input.managerId, productId: input.productId, quantity: input.quantity, specifications: specs, requiredDate: new Date(Date.now() + 14 * 86400000).toISOString(), deliveryLocation: input.deliveryLocation, createdAt: new Date().toISOString(), state: 'submitted', jobId })
      this.data.quotes.unshift({ id: quoteId, requestId: id, buyerId: this.currentUserId, managerId: input.managerId, jobId, revision: 0, status: 'request_received', total: 0, currency: 'KES', validUntil: new Date(Date.now() + 7 * 86400000).toISOString(), estimateLabel: 'Timing to be confirmed by your manager', lineItems: [], customerNote: input.notes || 'Your manager will confirm the specification and pricing.', history: [], internal: { shopId: '', productionCost: 0, managerMarkup: 0, printyFee: 0 } })
      this.data.jobs.unshift({ id: jobId, code: `PT-${String(Date.now()).slice(-4)}`, quoteId, requestId: id, buyerId: this.currentUserId, managerId: input.managerId, printerId: null, shopId: null, productId: product.id, quantity: input.quantity, specifications: specs, stage: 'Quote', status: 'Request received · manager review', detailState: 'request_received', actionOwner: 'Manager', nextAction: 'Review requirements and prepare a quotation', expectedDate: new Date(Date.now() + 14 * 86400000).toISOString(), createdAt: new Date().toISOString(), updatedAt: new Date().toISOString(), exception: false, timeline: [{ id: `${jobId}-created`, stage: 'Quote', title: 'Quote request submitted', description: `${product.name} request sent to ${manager.name}. ${input.notes}`.trim(), actor: user.name, at: new Date().toISOString() }], deliveryAddress: input.deliveryLocation })
      this.data.notifications.unshift({ id: `notice-${Date.now()}`, userId: input.managerId, jobId, type: 'quote_request', title: 'New quote request', message: `${user.name} requested a quote for ${product.name}.`, at: new Date().toISOString(), read: false })
      this.selectedJobId = jobId; this.toast = 'Request sent to your selected manager. No printer has been assigned automatically.'; this.busy = false; this.persist(); return jobId
    },
    sendMessage(jobId: string, body: string) {
      if (this.role === 'printer') { this.error = 'Printers cannot contact buyers directly. Message the manager through production notes.'; return }
      const job = this.resolveJob(jobId); if (!job || !body.trim()) { this.error = 'Write a message before sending.'; return }
      const senderId = this.role === 'buyer' ? job.buyerId : this.role === 'manager' ? job.managerId : this.currentUserId
      const recipientId = this.role === 'buyer' ? job.managerId : job.buyerId
      this.data.messages.unshift({ id: `message-${Date.now()}`, jobId, conversationId: `conversation-${job.buyerId}`, senderId, senderRole: this.role, recipientId, recipientRole: this.role === 'buyer' ? 'manager' : 'buyer', body: body.trim(), at: new Date().toISOString(), read: false })
      this.toast = 'Message added to this job conversation.'; this.persist()
    },
    registerBuyer(input: { name: string; email: string; phone: string; managerId: string }) {
      if (!input.name.trim() || !input.email.includes('@') || !/^\\+254\\s?7/.test(input.phone.trim()) || !input.managerId) { this.error = 'Enter your name, a valid email, a Kenyan +254 7 phone number, and choose a manager.'; return false }
      const id = `buyer-new-${Date.now()}`
      const user = { id, name: input.name.trim(), email: input.email.trim(), phone: input.phone.trim(), role: 'buyer' as const, initials: input.name.trim().split(/\\s+/).map(part => part[0]).slice(0, 2).join('').toUpperCase(), status: 'active' }
      this.data.users.push(user); this.data.buyers.push({ ...user, managerId: input.managerId }); this.setRole('buyer', id); this.toast = 'Demo profile created locally. No real account was registered.'; this.persist(); return true
    },
    markRead(id: string) { const item = this.data.notifications.find(notification => notification.id === id); if (item) item.read = true; this.persist() },
    loadScenario(id: string) {
      const scenario = this.data.scenarioPresets.find(item => item.id === id)
      if (!scenario) return
      this.data = copySeed(); this.selectedScenario = id; this.selectedJobId = scenario.jobId; this.setRole(this.role); this.toast = `Loaded “${scenario.name}” demonstration records.`; this.error = ''; this.persist()
    },
    resetDemo() { this.data = copySeed(); this.selectedScenario = 'successful-order'; this.selectedJobId = 'job-18'; this.followedJobIds = []; this.setRole(this.role); this.toast = 'Demo data reset to the original fictional records.'; this.error = ''; this.persist() },
    persist() {
      if (import.meta.client) { localStorage.setItem('printy-prototype-state-v1', JSON.stringify({ data: this.data, role: this.role, currentUserId: this.currentUserId, selectedScenario: this.selectedScenario, selectedJobId: this.selectedJobId, followedJobIds: this.followedJobIds })); window.dispatchEvent(new Event('printy-prototype-saved')) }
    },
    hydrate(remote = false) {
      if (!import.meta.client) return
      try { const saved = localStorage.getItem('printy-prototype-state-v1'); if (saved) { const parsed = JSON.parse(saved); if (parsed.data?.jobs && parsed.data?.users) { this.data = parsed.data as Dataset; if (!remote) { this.role = parsed.role || this.role; this.currentUserId = parsed.currentUserId || this.currentUserId; this.selectedScenario = parsed.selectedScenario || this.selectedScenario; this.selectedJobId = parsed.selectedJobId || this.selectedJobId }; this.followedJobIds = Array.isArray(parsed.followedJobIds) ? parsed.followedJobIds : this.followedJobIds } } } catch { localStorage.removeItem('printy-prototype-state-v1') }
    },
    toggleJobFollow(jobId: string) {
      if (!this.visibleJobs.some(job => job.id === jobId)) { this.error = 'This job cannot be followed from the current role.'; return }
      this.followedJobIds = this.followedJobIds.includes(jobId) ? this.followedJobIds.filter(id => id !== jobId) : [...this.followedJobIds, jobId]
      this.toast = this.followedJobIds.includes(jobId) ? 'Live following enabled for this job in this browser.' : 'Live following paused for this job.'
      this.persist()
    },
  },
})
