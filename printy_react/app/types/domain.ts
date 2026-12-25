export type Role = 'buyer' | 'manager' | 'printer' | 'admin'
export type MacroStage = 'Quote' | 'Artwork' | 'Payment' | 'Production' | 'Quality Check' | 'Delivery'
export type PaymentState = 'not_started' | 'pending' | 'failed' | 'confirmed' | 'timed_out'

export interface Person { id: string; name: string; email: string; phone: string; role: Role | 'admin'; initials: string; status: string }
export interface Manager { id: string; userId: string; name: string; initials: string; description: string; serviceArea: string; availability: string; demoOnly: boolean }
export interface Printer { id: string; name: string; shopId: string; role: 'printer'; initials: string; capabilities: string[]; status: string }
export interface JobEvent { id: string; stage: MacroStage; title: string; description: string; actor: string; at: string }
export interface Job {
  id: string; code: string; quoteId: string; requestId: string; buyerId: string; managerId: string; printerId: string | null; shopId: string | null; productId: string; quantity: number; specifications: Record<string, string>; stage: MacroStage; status: string; detailState: string; actionOwner: string; nextAction: string; expectedDate: string; createdAt: string; updatedAt: string; exception: boolean; timeline: JobEvent[]; deliveryAddress: string
}
export interface Quote { id: string; requestId: string; buyerId: string; managerId: string; jobId: string; revision: number; status: string; total: number; currency: string; validUntil: string; estimateLabel: string; lineItems: { label: string; quantity: number; total: number }[]; customerNote: string; history: { revision: number; total: number; createdAt: string; note: string }[]; internal: { shopId: string; productionCost: number; managerMarkup: number; printyFee: number } }
export interface Artwork { id: string; jobId: string; fileName: string; fileType: string; size: string; version: number; uploadedAt: string; uploadedBy: string; reviewState: string; reviewNote: string; demoFile: boolean }
export interface Payment { id: string; jobId: string; buyerId: string; amount: number; method: string; state: PaymentState; reference: string | null; payerPhone?: string; createdAt: string; attempts: { attempt: number; state: string; at: string }[] }
export interface Dataset {
  meta: { title: string; currency: string; generatedAt: string; fictional: boolean }
  users: Person[]; buyers: (Person & { managerId: string })[]; managers: Manager[]; printers: Printer[]; printShops: { id: string; name: string; contact: string; location: string; capabilities: string[]; internalNote: string; status: string }[]
  products: { id: string; name: string; category: string; description: string; unit: string; specifications: string[] }[]
  quoteRequests: { id: string; reference: string; buyerId: string; managerId: string; productId: string; quantity: number; specifications: Record<string, string>; requiredDate: string; deliveryLocation: string; createdAt: string; state: string; jobId: string }[]
  quotes: Quote[]; jobs: Job[]; artwork: Artwork[]; payments: Payment[]
  productionEvents: { id: string; jobId: string; printerId: string; activity: string; state: string; at: string; note: string }[]
  qualityChecks: { id: string; jobId: string; inspector: string; result: string; quantityVerified: number | null; defects: string[]; action: string; at: string }[]
  deliveries: { id: string; jobId: string; method: string; destination: string; state: string; dispatchAt: string | null; receiptConfirmed: boolean; recipient: string | null; note: string }[]
  messages: { id: string; jobId: string; conversationId: string; senderId: string; senderRole: string; recipientId: string; recipientRole: string; body: string; at: string; read: boolean }[]
  notifications: { id: string; userId: string; jobId: string; type: string; title: string; message: string; at: string; read: boolean }[]
  scenarioPresets: { id: string; name: string; description: string; jobId: string }[]
}
