import type { Dataset, Job, Role } from '~/types/domain'

const now = () => new Date().toISOString()
const addEvent = (job: Job, title: string, description: string, actor: string) => {
  job.timeline.push({ id: `${job.id}-event-${Date.now()}`, stage: job.stage, title, description, actor, at: now() })
  job.updatedAt = now()
}
const stage = (job: Job, value: Job['stage'], label: string, owner: string, action: string) => {
  job.stage = value; job.status = label; job.actionOwner = owner; job.nextAction = action
}
const notice = (data: Dataset, job: Job, title: string, message: string, role: Role = 'buyer') => {
  data.notifications.unshift({ id: `notification-${Date.now()}`, userId: role === 'buyer' ? job.buyerId : role === 'manager' ? job.managerId : job.printerId || job.managerId, jobId: job.id, type: title.toLowerCase().replaceAll(' ', '_'), title, message, at: now(), read: false })
}

export async function simulateAction(data: Dataset, role: Role, jobId: string, action: string, payload?: { total?: number; note?: string; phone?: string }): Promise<string> {
  await new Promise(resolve => setTimeout(resolve, 420))
  const job = data.jobs.find(item => item.id === jobId)
  if (!job) throw new Error('This job is no longer available in the demo data.')
  const actor = data.users.find(user => user.id === (role === 'buyer' ? job.buyerId : role === 'manager' ? job.managerId : role === 'printer' ? `user-p${(Number(job.printerId?.split('-')[1]) || 1)}` : 'user-admin'))?.name || role
  if (job.status.startsWith('Cancellation review requested') && action !== 'review_cancellation') throw new Error('This job is paused for manager review. No cancellation or refund has been assumed.')
  const fail = (reason: string): never => { throw new Error(reason) }
  if (role === 'printer' && action === 'message') fail('Printers communicate with the manager in this prototype, not directly with the buyer.')
  switch (action) {
    case 'accept_quote': {
      if (role !== 'buyer' || job.stage !== 'Quote') fail('Only the buyer can accept an open quotation.')
      const acceptedQuote = data.quotes.find(item => item.id === job.quoteId)
      if (!acceptedQuote || acceptedQuote.status !== 'quote_sent' || acceptedQuote.total <= 0) throw new Error('A manager-submitted quotation is required before you can accept.')
      acceptedQuote.status = 'accepted'
      stage(job, 'Artwork', 'Quote accepted · artwork needed', 'Buyer', 'Submit artwork for review')
      addEvent(job, 'Quotation accepted', 'You accepted the current buyer-facing quotation.', actor); notice(data, job, 'Quote accepted', 'The buyer accepted the quotation.', 'manager'); return 'Quotation accepted. Next, submit artwork for review.'
    }
    case 'request_revision':
      if (role !== 'buyer' || job.stage !== 'Quote') fail('This quotation cannot be revised now.')
      const revisionQuote = data.quotes.find(item => item.id === job.quoteId); if (!revisionQuote || revisionQuote.status !== 'quote_sent') throw new Error('Only a submitted quote can be returned for revision.')
      revisionQuote.status = 'revision_requested'; job.status = 'Revision requested'; job.detailState = 'revision_requested'; job.actionOwner = 'Manager'; job.nextAction = 'Send a revised quotation'
      addEvent(job, 'Revision requested', 'The buyer asked the manager to revisit the quotation.', actor); notice(data, job, 'Quote revision requested', 'A buyer has requested a quotation change.', 'manager'); return 'Your manager has been asked to revise the quote.'
    case 'revise_quote': {
      if (role !== 'manager' || job.stage !== 'Quote') fail('This quote is not available to revise.')
      const quote = data.quotes.find(item => item.id === job.quoteId)!
      if (!quote.internal.shopId) fail('Select a suitable production partner before preparing this quotation.')
      if (payload?.total !== undefined && (!Number.isFinite(payload.total) || payload.total < 1)) fail('Enter a positive buyer-facing quotation total.')
      quote.revision += 1; quote.total = payload?.total || quote.total || 18600; quote.history.push({ revision: quote.revision, total: quote.total, createdAt: now(), note: 'Demonstration revision prepared by the manager' }); quote.lineItems = [{ label: `${data.products.find(item=>item.id===job.productId)?.name || 'Print order'} · ${job.quantity.toLocaleString()} copies`, quantity: job.quantity, total: quote.total }]; quote.internal.productionCost = Math.round(quote.total * .62); quote.internal.managerMarkup = Math.round(quote.total * .20); quote.internal.printyFee = Math.round(quote.total * .04)
      quote.status = 'quote_sent'; job.detailState = 'quote_sent'; job.status = 'Quotation sent · awaiting buyer'; job.actionOwner = 'Buyer'; job.nextAction = 'Review the quotation'; const existingPayment = data.payments.find(item => item.jobId === job.id); if (existingPayment) { existingPayment.amount = quote.total; existingPayment.state = 'not_started'; existingPayment.reference = null } else data.payments.unshift({ id: `pay-${job.id}`, jobId: job.id, buyerId: job.buyerId, amount: quote.total, method: 'M-Pesa (simulated)', state: 'not_started', reference: null, createdAt: now(), attempts: [] }); addEvent(job, 'Quotation revised', `Revision ${quote.revision} sent for buyer review.`, actor); notice(data, job, 'Quote revised', 'A revised quotation is ready to review.'); return 'Revised quotation sent to the buyer.'
    }
    case 'reject_quote':
      if (role !== 'buyer' || job.stage !== 'Quote') fail('This quotation cannot be rejected now.')
      const declinedQuote = data.quotes.find(item => item.id === job.quoteId); if (!declinedQuote || declinedQuote.status !== 'quote_sent') throw new Error('Only a submitted quotation can be declined.')
      declinedQuote.status = 'declined'; job.status = 'Quotation declined'; job.actionOwner = 'None'; job.nextAction = 'No action required'; addEvent(job, 'Quotation declined', 'The buyer declined the quotation.', actor); return 'Quotation declined.'
    case 'upload_artwork': {
      if (role !== 'buyer' || job.stage !== 'Artwork') fail('Artwork upload is not available at this stage.')
      const versions = data.artwork.filter(file => file.jobId === job.id).length + 1
      data.artwork.unshift({ id: `art-${job.id}-${versions}`, jobId: job.id, fileName: `print-artwork-v${versions}.pdf`, fileType: 'PDF', size: '3.2 MB', version: versions, uploadedAt: now(), uploadedBy: actor, reviewState: 'under_review', reviewNote: 'Received; awaiting manager review.', demoFile: true })
      job.status = 'Artwork uploaded · under review'; job.detailState = 'under_review'; job.actionOwner = 'Manager'; job.nextAction = 'Review artwork'; addEvent(job, `Artwork version ${versions} submitted`, 'A simulated file record was added; no file was uploaded to a server.', actor); notice(data, job, 'Artwork submitted', 'Artwork is ready for manager review.', 'manager'); return 'Artwork added to the version history for review.'
    }
    case 'request_artwork_changes': {
      if (role !== 'manager' || job.stage !== 'Artwork') fail('Artwork is not awaiting manager review.')
      const file = data.artwork.find(item => item.jobId === job.id)
      if (file) { file.reviewState = 'changes_requested'; file.reviewNote = 'Please add 3 mm bleed and embed the fonts, then upload a corrected version.' }
      job.status = 'Artwork changes requested'; job.detailState = 'changes_requested'; job.actionOwner = 'Buyer'; job.nextAction = 'Upload corrected artwork'; job.exception = true; addEvent(job, 'Corrections requested', 'Manager requested 3 mm bleed and embedded fonts.', actor); notice(data, job, 'Artwork changes requested', 'Your manager left notes on your artwork.'); return 'Correction notes sent to the buyer.'
    }
    case 'approve_artwork': {
      if (role !== 'manager' || job.stage !== 'Artwork') fail('Artwork cannot be approved at this stage.')
      const file = data.artwork.find(item => item.jobId === job.id)
      if (!file) throw new Error('Upload an artwork version before approval.')
      file.reviewState = 'approved'; file.reviewNote = 'Approved for production preparation.'
      const approvedQuote = data.quotes.find(item => item.id === job.quoteId); if (approvedQuote && approvedQuote.total > 0 && !data.payments.some(item => item.jobId === job.id)) data.payments.unshift({ id: `pay-${job.id}`, jobId: job.id, buyerId: job.buyerId, amount: approvedQuote.total, method: 'M-Pesa (simulated)', state: 'not_started', reference: null, createdAt: now(), attempts: [] })
      stage(job, 'Payment', 'Artwork approved · payment ready', 'Buyer', 'Review and pay the approved amount')
      job.exception = false; addEvent(job, 'Artwork approved', 'Manager approved this version. Payment is now available.', actor); notice(data, job, 'Artwork approved', 'You can now continue to the simulated payment.'); return 'Artwork approved. The payment stage is now available.'
    }
    case 'initiate_payment': {
      if (role !== 'buyer' || job.stage !== 'Payment') fail('Payment is only available after artwork approval.')
      const approvedArtwork = data.artwork.find(item => item.jobId === job.id && item.reviewState === 'approved'); if (!approvedArtwork) fail('The manager must approve an artwork version before payment becomes available.')
      const payment = data.payments.find(item => item.jobId === job.id)
      if (!payment) throw new Error('No approved payment amount is available.')
      const payerPhone = payload?.phone || data.buyers.find(item => item.id === job.buyerId)?.phone || ''
      if (!/^2547\d{8}$/.test(payerPhone.replace(/\D/g,''))) fail('Enter a valid Kenyan mobile number in +254 7XX XXX XXX format.')
      payment.payerPhone = payerPhone
      if (payment.state === 'pending' || payment.state === 'timed_out') fail('A payment is awaiting confirmation or review. Do not start another attempt until its outcome is resolved.')
      payment.state = 'pending'; payment.createdAt = now(); payment.reference = null; payment.attempts.push({ attempt: payment.attempts.length + 1, state: 'awaiting confirmation', at: now() })
      job.status = 'Payment awaiting confirmation'; job.detailState = 'pending'; job.exception = false; job.actionOwner = 'Buyer'; job.nextAction = 'Wait for M-Pesa confirmation'; addEvent(job, 'Payment request sent', 'Simulated M-Pesa request sent; this is not confirmation of payment.', actor); return 'Payment request sent. Waiting for confirmation; do not retry yet.'
    }
    case 'confirm_payment': {
      if (role !== 'admin' || job.stage !== 'Payment') fail('Only the demo admin can simulate a payment-provider confirmation callback, and only while payment is pending.')
      const payment = data.payments.find(item => item.jobId === job.id); const approvedQuote = data.quotes.find(item => item.id === job.quoteId)
      if (!payment || !['pending','timed_out'].includes(payment.state)) throw new Error('Only a pending or unresolved timed-out payment can be confirmed in this demo.')
      if (!approvedQuote || payment.amount !== approvedQuote.total) fail('Payment amount does not match the approved buyer quotation. Keep this job out of production.')
      payment.state = 'confirmed'; payment.reference = `DEMO-${Math.floor(100000 + Math.random() * 899999)}`; payment.attempts.at(-1)!.state = 'confirmed'
      job.exception = false; stage(job, 'Production', 'Payment confirmed · production setup', 'Manager', 'Assign a production partner')
      addEvent(job, 'Payment confirmed', 'Confirmation simulated; no real money moved.', actor); notice(data, job, 'Payment confirmed', 'The order is ready for production coordination.', 'manager'); return 'Payment marked confirmed in the local demo. No transaction occurred.'
    }
    case 'timeout_payment': {
      if (role !== 'admin') fail('Only the demo admin can simulate a payment-provider timeout.')
      const payment = data.payments.find(item => item.jobId === job.id)
      if (!payment || payment.state !== 'pending') throw new Error('Only an awaiting payment request can time out.')
      payment.state = 'timed_out'; payment.attempts.at(-1)!.state = 'timed_out'; job.status = 'Payment response timed out · outcome review'; job.detailState = 'timed_out'; job.actionOwner = 'Manager'; job.nextAction = 'Check transaction outcome before another attempt'; job.exception = true; addEvent(job, 'Payment response timed out', 'No verified result was received. Do not assume success or failure; review before retry.', actor); notice(data, job, 'Payment outcome needs review', 'The attempt timed out without a verified result. Do not retry blindly.', 'manager'); notice(data, job, 'Payment still being checked', 'The M-Pesa result is not verified. Do not retry while your manager reviews it.'); return 'Payment timed out and remains unresolved; no production was started.'
    }
    case 'fail_payment': {
      if (role !== 'admin') fail('Only the demo admin can simulate a payment-provider failure callback.')
      const payment = data.payments.find(item => item.jobId === job.id)
      if (!payment || !['pending','timed_out'].includes(payment.state)) throw new Error('There is no pending or unresolved attempt to fail.')
      payment.state = 'failed'; payment.attempts.at(-1)!.state = 'failed'; job.status = 'Payment failed · retry available'; job.detailState = 'failed'; job.exception = true; job.actionOwner = 'Buyer'; job.nextAction = 'Retry payment'; addEvent(job, 'Payment not completed', 'Simulated payment attempt failed. No production has started.', actor); notice(data, job, 'Payment failed', 'The payment attempt did not complete. You can retry.'); return 'Simulated payment failure recorded. Production remains blocked.'
    }
    case 'assign_printer':
      if (role !== 'manager' || job.stage !== 'Production') fail('Printer assignment is not available now.')
      if (data.payments.find(item => item.jobId === job.id)?.state !== 'confirmed') fail('Production cannot be assigned before payment is confirmed.')
      const selectedQuote = data.quotes.find(item => item.id === job.quoteId); const chosenShopId = selectedQuote?.internal.shopId || job.shopId
      if (!chosenShopId || !data.printShops.some(shop => shop.id === chosenShopId)) throw new Error('Select a suitable production partner before sending an assignment; no printer is assigned automatically.')
      const assignedPrinter = data.printers.find(item => item.shopId === chosenShopId)
      if (!assignedPrinter) throw new Error('The selected shop has no available production account in this demo.')
      job.shopId = chosenShopId; job.printerId = assignedPrinter.id; job.status = 'Assignment sent · awaiting printer'; job.detailState = 'assigned'; job.actionOwner = 'Printer'; job.nextAction = 'Accept or decline assignment'; addEvent(job, 'Production assignment sent', 'A fictional production partner was selected by the manager.', actor); notice(data, job, 'New production assignment', 'A production ticket is ready to review.', 'printer'); return 'Assignment sent to a demonstration printer.'
    case 'accept_assignment':
      if (role !== 'printer' || job.stage !== 'Production' || job.detailState !== 'assigned') fail('This assignment is not available to this printer.')
      if (data.payments.find(item => item.jobId === job.id)?.state !== 'confirmed') fail('Production cannot start before payment is confirmed.')
      job.detailState = 'accepted'; job.status = 'Assignment accepted · production queued'; job.actionOwner = 'Printer'; job.nextAction = 'Start printing'; addEvent(job, 'Assignment accepted', 'Printer accepted the production work.', actor); notice(data, job, 'Production accepted', 'The printer accepted the assignment.', 'manager'); notice(data, job, 'Production started', 'Your print order is moving into production.'); return 'Assignment accepted.'
    case 'reject_assignment':
      if (role !== 'printer' || job.stage !== 'Production') fail('This assignment cannot be rejected now.')
      const declineNote = payload?.note?.trim(); if (!declineNote) throw new Error('Add a short reason so the manager can reassign this work.')
      job.detailState = 'reassignment_required'; job.status = 'Printer declined · reassignment needed'; job.actionOwner = 'Manager'; job.nextAction = 'Select another production partner'; job.exception = true; addEvent(job, 'Assignment declined', declineNote, actor); notice(data, job, 'Printer declined assignment', 'Choose another production partner.', 'manager'); return 'Manager notified. The job remains in Production.'
    case 'reassign_printer':
      if (role !== 'manager' || job.stage !== 'Production' || job.detailState !== 'reassignment_required') fail('This job does not need reassignment.')
      job.printerId = 'printer-2'; job.shopId = 'shop-2'; job.detailState = 'assigned'; job.status = 'New assignment sent'; job.actionOwner = 'Printer'; job.nextAction = 'Accept or decline assignment'; job.exception = false; addEvent(job, 'New production partner selected', 'A second fictional partner received the assignment.', actor); return 'New assignment sent; original decline remains in history.'
    case 'production_update':
      if (role !== 'printer' || job.stage !== 'Production') fail('Production progress cannot be updated now.')
      if (job.detailState === 'delayed') fail('Resolve the reported delay with the manager before advancing production.')
      if (job.detailState === 'rework') { stage(job, 'Quality Check', 'Rework complete · reinspection needed', 'Manager', 'Request a quality reinspection'); job.detailState = 'reinspection'; job.exception = true }
      else if (job.detailState === 'finishing') { stage(job, 'Quality Check', 'Production complete · quality check needed', 'Manager', 'Inspect the finished work'); job.detailState = 'pending'; job.exception = false }
      else if (job.detailState === 'printing') { job.detailState = 'finishing'; job.status = 'Finishing in progress'; job.actionOwner = 'Printer'; job.nextAction = 'Complete finishing and submit for inspection' }
      else if (job.detailState === 'accepted') { job.detailState = 'printing'; job.status = 'Printing in progress'; job.actionOwner = 'Printer'; job.nextAction = 'Record printing progress' }
      else { job.detailState = 'printing'; job.status = 'Printing in progress'; job.actionOwner = 'Printer'; job.nextAction = 'Record printing progress' }
      data.productionEvents.unshift({ id: `prod-${Date.now()}`, jobId: job.id, printerId: job.printerId || 'printer-1', activity: 'Production progress', state: job.detailState, at: now(), note: 'Progress recorded in prototype.' }); addEvent(job, job.stage === 'Quality Check' ? 'Production completed' : 'Production update', 'Printer recorded a production step.', actor); notice(data, job, job.stage === 'Quality Check' ? 'Production completed' : 'Production update', job.stage === 'Quality Check' ? 'The manager will arrange a quality check next.' : 'Your order has a new production update.'); notice(data, job, 'Production activity updated', 'A production ticket was updated.', 'manager'); return 'Production update recorded.'
    case 'report_delay':
      if (job.stage !== 'Production') fail('There is no active production stage to update.')
      job.detailState = 'delayed'; job.status = 'Production delayed · manager coordinating'; job.actionOwner = 'Manager'; job.nextAction = 'Coordinate a revised production plan'; job.exception = true; addEvent(job, 'Production delay reported', 'An issue requires manager coordination before work continues.', actor); notice(data, job, 'Production delay', 'Your manager is coordinating an updated plan.'); notice(data, job, 'Production exception', 'A printer reported a delay; coordinate a revised plan.', 'manager'); return 'Delay recorded and the manager has been notified.'
    case 'resolve_delay':
      if (role !== 'manager' || job.detailState !== 'delayed') fail('No production delay is awaiting resolution.')
      job.detailState = 'printing'; job.status = 'Production resumed'; job.actionOwner = 'Printer'; job.nextAction = 'Record production progress'; job.exception = false; addEvent(job, 'Production plan updated', 'Manager coordinated a revised plan; printer can resume.', actor); return 'The updated plan is visible to the printer.'
    case 'quality_fail':
      if (!['manager','admin'].includes(role) || job.stage !== 'Quality Check' || job.detailState === 'failed') fail('Quality checks are only available at inspection; a failed check must be reworked first.')
      job.detailState = 'failed'; job.status = 'Quality check failed · rework required'; job.actionOwner = 'Manager'; job.nextAction = 'Arrange corrective rework'; job.exception = true; data.qualityChecks.unshift({ id: `qc-${Date.now()}`, jobId: job.id, inspector: actor, result: 'failed', quantityVerified: null, defects: ['Colour variation on sample sheets'], action: 'Correct and resubmit for inspection.', at: now() }); addEvent(job, 'Quality check failed', 'Defects recorded. Delivery is blocked until reinspection passes.', actor); notice(data, job, 'Quality check failed', 'Corrective action is underway.'); return 'Quality failure recorded. Delivery remains blocked.'
    case 'start_rework':
      if (role !== 'manager' || job.stage !== 'Quality Check' || job.detailState !== 'failed') fail('This job is not awaiting quality rework.')
      stage(job, 'Production', 'Corrective rework in progress', 'Printer', 'Complete the corrective run'); job.detailState = 'rework'; addEvent(job, 'Rework arranged', 'Manager requested corrective production before reinspection.', actor); return 'Rework ticket returned to Production; past quality failure is retained.'
    case 'quality_pass':
      if (!['manager','admin'].includes(role) || job.stage !== 'Quality Check' || job.detailState === 'failed') fail('Quality approval is blocked after a failure; corrective rework and reinspection are required.')
      data.qualityChecks.unshift({ id: `qc-${Date.now()}`, jobId: job.id, inspector: actor, result: 'passed', quantityVerified: job.quantity, defects: [], action: 'Quantity and print quality verified.', at: now() }); stage(job, 'Delivery', 'Quality approved · arrange delivery', 'Manager', 'Arrange dispatch'); job.detailState = 'passed'; job.exception = false; addEvent(job, 'Quality check passed', 'Delivery can now be arranged.', actor); notice(data, job, 'Quality check passed', 'The order has passed inspection; your manager will coordinate delivery.'); return 'Quality approved. Delivery is now available.'
    case 'dispatch_delivery':
      if (role !== 'manager' || job.stage !== 'Delivery' || job.detailState !== 'passed') fail('Dispatch is only available after quality approval and before the first dispatch.')
      job.detailState = 'dispatched'; job.status = 'Dispatched · awaiting handover'; job.actionOwner = 'Buyer'; job.nextAction = 'Confirm receipt'; const delivery = data.deliveries.find(item => item.jobId === job.id); if (delivery) { delivery.state = 'dispatched'; delivery.dispatchAt = now() } else data.deliveries.unshift({ id: `del-${Date.now()}`, jobId: job.id, method: 'Managed courier (demo)', destination: job.deliveryAddress, state: 'dispatched', dispatchAt: now(), receiptConfirmed: false, recipient: null, note: 'Demonstration only.' }); addEvent(job, 'Dispatch recorded', 'Dispatch is not proof of delivery. Waiting for recipient handover.', actor); notice(data, job, 'Order dispatched', 'Your order is on its way; confirm receipt only after handover.'); return 'Dispatch recorded; job is not complete until receipt is confirmed.'
    case 'fail_delivery':
      if (job.stage !== 'Delivery') fail('Delivery is not at an active stage.')
      job.detailState = 'delivery_failed'; job.status = 'Delivery attempt unsuccessful'; job.actionOwner = 'Manager'; job.nextAction = 'Reschedule handover'; job.exception = true; const d = data.deliveries.find(item => item.jobId === job.id); if (d) d.state = 'delivery_failed'; addEvent(job, 'Delivery attempt unsuccessful', 'The order remains open until a new handover is confirmed.', actor); notice(data, job, 'Delivery needs rescheduling', 'Your manager will coordinate another delivery attempt.'); return 'Delivery issue recorded.'
    case 'record_delivery_failure': {
      if (role !== 'manager' || job.stage !== 'Delivery' || job.detailState !== 'dispatched') fail('A dispatched delivery must be active before recording a failed handover.')
      job.detailState = 'delivery_failed'; job.status = 'Delivery attempt unsuccessful'; job.actionOwner = 'Manager'; job.nextAction = 'Reschedule handover'; job.exception = true; const item = data.deliveries.find(value => value.jobId === job.id); if (item) item.state = 'delivery_failed'; addEvent(job, 'Delivery attempt unsuccessful', 'Manager recorded that handover did not complete.', actor); notice(data, job, 'Delivery needs rescheduling', 'The manager is coordinating another handover attempt.'); return 'Failed handover recorded. The order remains open.'
    }
    case 'reschedule_delivery':
      if (role !== 'manager' || job.stage !== 'Delivery' || job.detailState !== 'delivery_failed') fail('No failed delivery is awaiting rescheduling.')
      job.detailState = 'dispatched'; job.status = 'Delivery rescheduled · awaiting handover'; job.actionOwner = 'Buyer'; job.nextAction = 'Confirm receipt'; job.exception = false; const deliveryItem = data.deliveries.find(item => item.jobId === job.id); if (deliveryItem) deliveryItem.state = 'dispatched'; addEvent(job, 'Delivery rescheduled', 'A new handover attempt has been arranged.', actor); return 'A new handover attempt is scheduled in the demo.'
    case 'confirm_receipt':
      if (role !== 'buyer' || job.stage !== 'Delivery' || job.detailState !== 'dispatched') fail('Receipt can only be confirmed after dispatch.')
      job.detailState = 'completed'; job.status = 'Delivered · order complete'; job.actionOwner = 'None'; job.nextAction = 'No action required'; const deliveryDone = data.deliveries.find(item => item.jobId === job.id); if (deliveryDone) { deliveryDone.state = 'completed'; deliveryDone.receiptConfirmed = true; deliveryDone.recipient = actor } addEvent(job, 'Receipt confirmed', 'Buyer confirmed handover; order is complete.', actor); notice(data, job, 'Order completed', 'The buyer confirmed receipt.', 'manager'); return 'Receipt confirmed. This order is complete.'
    case 'request_cancellation_review':
      if (role !== 'buyer' || ['Quote'].includes(job.stage) || job.detailState === 'completed') fail('Use request withdrawal or quote decline before acceptance. A paid/active job needs manager review.')
      job.status = 'Cancellation review requested · job paused'; job.actionOwner = 'Manager'; job.nextAction = 'Review cancellation request with buyer'; job.exception = true; addEvent(job, 'Cancellation review requested', 'The order is paused for manager review. No cancellation or refund has been assumed.', actor); notice(data, job, 'Cancellation review requested', 'Review the request and discuss next steps with the buyer.', 'manager'); return 'Review requested. This does not cancel the job or promise a refund.'
    case 'review_cancellation':
      if (role !== 'manager' || !job.status.startsWith('Cancellation review requested')) fail('There is no cancellation request waiting for manager review.')
      job.status = 'Cancellation request reviewed · follow-up needed'; job.actionOwner = 'Manager'; job.nextAction = 'Agree the next plan with the buyer'; job.exception = false; addEvent(job, 'Cancellation request reviewed', 'Manager recorded a review. The order is not marked cancelled and no refund has been assumed.', actor); notice(data, job, 'Cancellation request reviewed', 'Your manager will confirm the next plan.'); return 'Review recorded. No cancellation or refund was automatically applied.'
    case 'cancel_request':
      if (role !== 'buyer' || job.stage !== 'Quote') fail('A paid or in-production job cannot be cancelled as a simple request withdrawal.')
      job.status = 'Request withdrawn'; job.detailState = 'cancelled'; job.actionOwner = 'None'; job.nextAction = 'No action required'; job.exception = false; addEvent(job, 'Request withdrawn', 'No payment or production was started.', actor); return 'Request withdrawn before acceptance.'
    default: return fail('That action is not available for this role and stage.')
  }
}
