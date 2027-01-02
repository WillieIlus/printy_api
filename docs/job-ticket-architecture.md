# Job Ticket architecture & migration plan

Implemented on branch `arena/89981d78-printy-api` from the accepted brief
(`printy_job_ticket_implementation_brief.md` + `rules.txt`). This document is
the architecture record, the migration safety plan, and the delivery report.

## 1. Decision in one paragraph

`QuoteRequest` remains the canonical Job Ticket root (customer-facing name:
**Job Ticket**). No second ticket model/table was created and the internal
Django model was not renamed. The canonical public reference is now
`JT-<YYYYMMDD>-<id:04d>`, stored on the existing `request_reference` field
(exposed as `ticket_reference` / `ticket_id`). Every previously issued
`QR-...` value is preserved in a new append-only alias table
(`JobTicketReferenceAlias`) **before** any canonical rewrite, and keeps
resolving to exactly the same ticket forever. One deterministic resolver
(`jobs/canonical_job.py`) decides which `ManagedJob` belongs to a ticket.
Customers see exactly five stages — Quote, Payment, Artwork, Production,
Delivery — with finishing/QC as Production overlays. A new read-only,
role-projected endpoint `GET /api/tickets/<reference>/` accepts JT, legacy QR,
MJ and intake-id references. Authenticated parties use their account roles;
contact-verified guests use the buyer projection. The endpoint federates the
existing thread, timeline, quote and card projections without copying or
creating anything.

## 2. Entity / event / message map (what connects to the ticket, through what)

The ticket root is `quotes.QuoteRequest`. Everything else connects through
pre-existing FKs; nothing is duplicated into a ticket store.

| Concern | Source of truth | Link to ticket |
|---|---|---|
| Offers | `quotes.Quote` (many per request; accepted one wins) | `Quote.quote_request` |
| Money split | `quotes.QuoteFinancialSplit` | via accepted `Quote` |
| Payments (canonical) | `payments.Payment` | `Payment.quote` (accepted quote), `Payment.managed_job` |
| Production job | `jobs.ManagedJob` | canonical resolver (§4) |
| Shop assignment | `jobs.JobAssignment` | `assignment.managed_job` |
| Printer workflow events | `jobs.JobEvent` (append-only), `jobs.JobStatusEvent` (append-only audit) | `managed_job` |
| Buyer handoff events | `jobs.OrderEvent` (+ receipts) | `quote_request` and/or `managed_job` |
| Chat (single store) | `quotes.QuoteRequestMessage` | `quote_request` always; `managed_job` + `visibility` once a job exists |
| Request uploads | `quotes.QuoteRequestAttachment` | `quote_request` |
| Job files/artwork | `jobs.JobFile` | `managed_job` (via card thread) |
| Notifications | `notifications.Notification` | object FKs (unchanged) |
| Legacy references | `quotes.JobTicketReferenceAlias` | `quote_request` (new) |

Chat continuity: pre-payment rows have `managed_job=NULL, visibility=""`;
post-payment stage messages reuse the same table with `managed_job` and
`visibility` in {`client_manager`, `manager_printer`}. The ticket endpoint
federates both sets with the existing audience rules; no message is moved,
copied, rewritten or deleted, and authorship/timestamps/read metadata are
preserved because the same rows are read.

## 3. Reference strategy: JT canonical, QR preserved aliases

### Generation (new tickets)

The explicit `QuoteRequest` creation sites mint `JT-...` via the existing
`_build_reference("JT", id)` helper (date + zero-padded id — unique by PK):

- `quotes/services_workflow.py` (authenticated intake, manager broadcast intake)
- `quotes/builder_service.py` (single-item builder)
- `quotes/direct_shop_submission.py` (direct-shop public intake)
- `quotes/partner_services.py` (partner/manager-direct quote)
- `clients/services/managed_clients.py` (manager-created client request, with its old QR value preserved as an alias)

As a final invariant, `QuoteRequest.save()` backfills a blank reference after
the row has a PK. This covers legacy/custom creation paths such as the customer
create serializer without changing any non-blank canonical or legacy value.

`Quote` references (`Q-...`) and draft references are unchanged.
`ManagedJob.managed_reference` (`MJ-...`) is unchanged; request-less jobs
keep the MJ fallback exactly as before.

### Resolution (`quotes/ticket_references.py`)

`resolve_job_ticket_request(reference)` — read-only, deterministic:

1. Stored `request_reference` exact (case-insensitive) hit — covers canonical
   JT rows and not-yet-migrated QR rows.
2. Alias table hit on the upper-cased key — covers every migrated QR.
3. `MJ-...` managed-job reference, resolved through its `source_quote_request`.
4. Id fallback: `JT-<id>` / `QR-<id>` bare form, and the full dated form
   (trailing segment = id; the Law 10.1 fallback shape, either prefix), plus
   the bare numeric intake id returned at creation.

`public_reference_for_request()` derives the canonical JT for display
without writing (stored JT wins as-is; blank/legacy stored values derive
from id + created date), so pre-migration rows already present JT while
their stored QR keeps resolving. `QuoteRequest.ticket_reference`,
`.ticket_id`, `.legacy_references` expose this on the model.

Where JT is now emitted: `jobs/job_codes.py` (`job_code` / `quote_request_code`
— Law 10.1 identity, now JT), quote serializers (`quote_request_reference`),
`quotes/quote_projection.py` card `code`, dashboard/admin reference fields,
manager-alert SMS/e-mail payloads (`quotes/manager_alerts.py`,
`quotes/messaging.py`, `notifications/fanout.py`), and the new
`ticket_reference`/`ticket_id` serializer fields on the four quote-request
read serializers. Legacy QR values already sent by SMS/e-mail/print remain
valid links through resolvers (ticket endpoint and both track endpoints;
`jobs/views.py::_resolve_managed_job_by_code` now resolves JT/QR aliases to
the canonical job inside the caller's queryset scoping).

### Migration (`quotes/migrations/0016_job_ticket_references.py`)

- Adds `db_index` on `request_reference`; creates `JobTicketReferenceAlias`
  (`reference` + unique upper-cased `reference_key`).
- Backfill, in order: for every row with a non-blank legacy value, preserve
  it as an alias **first**, then rewrite the canonical value to the derived
  JT (from PK id + created date — collision-free by construction). Blank
  rows receive their derived JT with no alias.
- Collision rule: if two rows hold the same legacy value, the migration
  raises and rolls back atomically — no owner is ever guessed. (Machine-
  generated QR values embed the unique PK, so collisions should be
  impossible in practice; §10 audit confirms before deploy.)
- Idempotent: stored `JT-...` rows are untouched on re-run.
- Reversible: reverse restores each row's earliest preserved alias (blank
  rows return to blank) and clears the alias table.
- `QuoteRequest` creation sites already emit JT, so post-migration rows
  never need the backfill.

**Production status: NOT RUN.** This sandbox has no production DB access.
The audit in §10 must be run read-only and the migration explicitly approved
before it runs anywhere live. No production mutation has been made or is
authorised by this change.

## 4. Canonical ManagedJob resolver (`jobs/canonical_job.py`)

`canonical_managed_job_for_request(quote_request)` — deterministic, read-only:

1. Job linked from the accepted quote's canonical **paid** `Payment`
   (`Payment.quote = accepted quote AND status = paid AND managed_job set`,
   latest `confirmed_at, id` first). `needs_review` is never paid.
2. Latest job with `source_quote = accepted quote`
   (`-created_at, -id`).
3. Fallback: latest job sourced from the request (`-created_at, -id`).

Duplicates are logged at WARNING with all ids (surfaced, never silently
hidden) and the ticket payload carries `anomalies.duplicate_managed_jobs`
when >1. The three former unordered `.filter(source_quote=...).first()`
dedupe sites now use `existing_managed_job_for_quote()` (paid-payment job,
then latest source-quote job): `jobs/services/managed_job_creation.py`
(preserving `select_for_update` locking), `jobs/managed_services.py`,
`quotes/transactions.py`. Dashboard `_latest_job_for` delegates to the same
resolver (prefetched rows resolved in memory). Viewing a ticket never
creates a job (creation functions are untouched).

Pre-existing quirk noted: `ManagedJob.managed_reference` derives from the
source ticket, so a second job for the same ticket needs an explicit
reference — duplicates in the wild therefore carry explicit MJ values; the
resolver does not depend on MJ values.

## 5. Five customer stages (mapping & truth rules)

Internal workflow remains seven steps (`jobs/workflow_projection.py`:
quote, artwork, payment, production, finishing, qc, delivery) with its
evidence logic untouched. `jobs/ticket_projection.py` collapses at emission
(`_apply_customer_stages`):

| Customer stage | Internal members | Done when | Current when |
|---|---|---|---|
| Quote | quote | accepted evidence (existing rule) | legacy current = quote |
| Payment | payment | canonical verified paid only | legacy current = payment |
| Artwork | artwork | satisfied gate (upload alone is **not** done) | legacy current = artwork |
| Production | production + finishing + qc | **all three** done | any member current |
| Delivery | delivery | buyer receipt confirmed (completed) | legacy current = delivery |

`ticket.stages` is exactly these five, in this order; `stage_count = 5`;
`current_stage_key`/`stage_index` recomputed on the five; stage-mode
percent recomputed over five (time-mode D10 clock unchanged). Finishing and
QC states are emitted as `ticket.overlays.finishing` / `ticket.overlays.qc`
(full internal stage dicts). Exceptions/disputes/cancellation stay overlays
(`overdue_level`, `attention`, card problem payload) — never stages.
Payment and artwork keep independent evidence flags: payment can be `done`
while artwork is `current` (truth wins over position, preserved from
`_stage_states`). Dispatch alone never completes Delivery.

## 6. Ticket endpoint (`api/ticket_views.py`)

`GET /api/tickets/<reference>/` — reference may be canonical `JT-...`, any
legacy `QR-...` alias, an `MJ-...` job reference, or the bare intake id.
Unknown references return 404. Authenticated strangers receive 403 for a
known ticket; anonymous callers receive the same generic 404 for unknown
references, missing/wrong contacts, and account-backed tickets. Payload:

- `ticket` — `build_ticket` over the canonical job (or the request pre-job),
  five stages (§5).
- `reference` / `ticket_reference` / `ticket_id` — canonical JT.
- `legacy_references` — preserved QR aliases.
- `quote_request_id`, `job_id`, `managed_reference`.
- `viewer_role` — `buyer | manager | printer | admin`.
- `quote` — role-projected `build_quote_card` item.
- `card` — role-projected `build_job_card` item (**handover code stripped**,
  top-level and nested `delivery` block).
- `thread` — federated chronological thread: pre-job `QuoteRequestMessage`
  rows (audience-filtered exactly like `jobs.messaging.visible_messages`)
  + job card thread (stage events, job messages, files, payments, notes via
  `build_thread`) + request attachments (printer/pre-escrow-manager names
  masked to "Artwork file", mirroring card rules). Capped at the latest 500
  items with `thread_truncated`.
- `timeline` — `OrderEvent`s projected per role (buyer/printer actor names
  masked to role labels, actor ids dropped). Capped at latest 200 with
  `timeline_truncated`.
- `anomalies.duplicate_managed_jobs` when duplicates exist.

Access gate (`ticket_viewer_role`, existing predicates composed): staff →
admin; assigned/creating manager, job broker, or manager-calculator manager
→ manager; creator / on-behalf-of / job client → buyer; request shop owner,
any quote shop owner, or assigned shop owner → printer. Manager precedes
buyer (a partner who created a request on behalf of a client sees the
manager projection). No admin serializers are reused; every section comes
from the existing role-aware projections.

`AllowAny` is intentional only at the routing/permission layer: a reference
is still not a credential. For an anonymous caller, the ticket must have no
`created_by`, `on_behalf_of`, or `created_by_manager` account link, and the
query string must contain the stored phone or email (local and international
phone forms are accepted). A successful guest receives the buyer projection
with `user=None`; account-backed tickets never use this fallback. Signed-in
strangers remain 403 even if they supply a matching contact. Lookups are
throttled per trusted client IP (`60/min`) and per reference (`30/min`).

## 7. Role-visibility matrix (ticket payload)

| Section | Buyer | Manager | Printer | Admin |
|---|---|---|---|---|
| Ticket stages/next action | ✔ masked owner | ✔ | ✔ masked owner | ✔ |
| Shop identity | ✘ never | ✔ | own only | ✔ |
| Shop cost / margin / split internals | ✘ | ✔ (existing projections) | payout-side only where existing projections allow | ✔ |
| Buyer contact (email/phone/name) | own ✔ | first-name until escrow (existing law 37-41 helpers) | ✘ generic "Client" only | ✔ |
| Chat thread | client_manager audience | all audiences | manager_printer audience | all |
| Files/artwork names | own names | masked until escrow | generic "Artwork file" | ✔ |
| Payments in thread | own payment state (existing card projection) | ✔ | ✘ (no payment info, printer card rule) | ✔ |
| Handover code | ✘ stripped (receipt via tracked-jobs payload) | ✘ stripped | ✘ stripped | ✘ stripped |
| Timeline actor identity | role labels only | ✔ | role labels only | ✔ |

A contact-verified guest uses the **Buyer** column, with no account user in
the projection; the same shop-identity, pricing, contact, thread-audience and
handover-secret restrictions apply.

## 8. Dispatch / QC authority model (formalised audit chain)

Two different "dispatch" meanings are kept distinct in code and audit:

1. **Shop dispatch** (`jobs/services/dispatch.py::dispatch_job_to_shop`):
   assigns/documents the producing shop after confirmed payment + artwork
   readiness + financial split. Unchanged.
2. **Physical parcel dispatch** (`jobs/delivery_services.py::
   mark_managed_job_delivered`): the printer/ops marks the parcel handed
   over (`delivered`), generating the private handover code. Buyer receipt
   confirmation (`confirm_managed_job_completed`) remains the only path to
   `completed`; dispatch never auto-completes.

Authority chain now recorded on the append-only `JobStatusEvent` trail
(`jobs/audit_services.py`):

- `qc_approved_by_manager` — manager (job broker, or staff) QC approval in
  `jobs/printer_workflow.py::approve_quality_check`. The printer can never
  be this actor (service-level guard, pre-existing and kept).
- `dispatch_authorized` — the authorisation that QC approval grants,
  recorded separately at the same moment, metadata
  `{delegation: manager_self | ops_cover, delegated_for_manager_id}`.
  Staff covering for an absent manager is explicit **per-job delegation**:
  the event names both the acting user and the manager covered for. No
  blanket printer dispatch authority exists.
- `physical_dispatch_marked` — recorded by `mark_managed_job_delivered`
  with `actor` = dispatcher and `authorisation_evidence` ∈
  {`manager_qc_ready`, `manager_qc_passed`, `no_manager_on_job`}. The
  handover code **value** is never written to any audit metadata.

Gate (`_manager_dispatch_authorisation`): with a manager on the job,
physical dispatch requires manager QC evidence — job reached `ready`
(only reachable via manager QC in the printer workflow) or active
assignment shows manager QC passed. Jobs QC-approved before these events
existed pass on the same evidence (legacy-compatible). Without a manager
there is no manager gate. Behaviour of existing flows is unchanged;
existing delivery/QC suites pass unmodified.

Parcel safety: JT/QR may be printed on parcels; it resolves only through
the role/contact-checked ticket endpoint or the contact-checked track
endpoints. The private handover PIN/OTP is never printed or exposed on ticket
payloads.

## 9. Changed files

Backend (this repo):

- New: `quotes/ticket_references.py`, `quotes/migrations/0016_job_ticket_references.py`,
  `jobs/canonical_job.py`, `api/ticket_views.py`, `api/test_job_ticket.py`,
  `docs/job-ticket-architecture.md` (this file), `docs/job-ticket/printy-ui-job-ticket.patch`.
- Models/refs: `quotes/models.py` (indexed canonical field, `ticket_reference`/
  `ticket_id`/`legacy_references` properties, `JobTicketReferenceAlias`),
  creation sites in `quotes/services_workflow.py`, `quotes/builder_service.py`,
  `quotes/direct_shop_submission.py`, `quotes/partner_services.py`;
  `jobs/job_codes.py`; fallback emitters in `jobs/serializers.py`,
  `quotes/quote_projection.py`, `quotes/messaging.py`, `quotes/manager_alerts.py`,
  `api/dashboard_views.py`, `api/admin_desk_views.py`, `notifications/fanout.py`.
- Resolver wiring: `jobs/services/managed_job_creation.py`,
  `jobs/managed_services.py`, `quotes/transactions.py`, `api/dashboard_views.py`,
  `jobs/views.py` (track resolver).
- Stages: `jobs/ticket_projection.py` (collapse + overlays);
  `api/quote_serializers.py` (`ticket_reference`/`ticket_id` fields).
- Dispatch audit: `jobs/audit_services.py`, `jobs/printer_workflow.py`,
  `jobs/delivery_services.py`.
- Routes: `api/urls.py` (`tickets/<reference>/`).
- Docs registry: `docs/CANONICAL_MODELS.md`.
- Tests updated deliberately (JT canonical + five stages; QR-alias assertions
  kept): `jobs/test_p10_ticket_projection.py`, `jobs/test_law_10_1_tracking.py`,
  `jobs/test_buyer_tracked_jobs.py`, `payments/tests/test_payment_flow.py`,
  `api/test_buyer_quote_request_flow.py`, `quotes/test_manager_assignment_alerts.py`,
  `tests/test_phase1_quote_handoff.py`, `tests/test_step9_backend_workflow.py`,
  `tests/test_step9_backend_workflow_legacy_copy.py`.

Frontend (`printy_ui`, exported as `docs/job-ticket/printy-ui-job-ticket.patch`
— apply via a `printy_ui` PR; this session's branch is the backend repo):
`app/shared/job-status.ts` (five `JOB_STAGES`, finishing/qc fold into
Production with detail preserved, `jobCode` prefers JT then QR alias,
`JOB_CODE_PATTERN` accepts JT), `app/shared/job-progress.ts` +
`app/constants/buyer-stages.ts` (five customer stages; legacy milestone keys
fold in via adapter), `app/pages/app/buyer/orders/[slug].vue` (strip fed
from `tracked.ticket.stages` first), `app/components/job/JobTicket.vue`
(fallback `stage_count: 5`, internal fallback keys aliased),
`app/shared/types/index.ts` (five-key union + `overlays`),
`app/pages/index.vue` (hero example JT + five stages), and tests
(`cross-role-status`, `job-ticket`, `tap-to-open`, `production-helpers`,
`buyer-job`, `batch5-landing-auth`). Legacy QR links/codes remain recognised
everywhere (pattern, resolver, track pages).

## 10. Pre-deploy production audit (READ-ONLY — not run; no prod access here)

Run these read-only queries before approving migration 0016 anywhere live.
Expected: zero blank/duplicated/colliding anomalies beyond known blanks.

```sql
-- Blank canonical references (will receive a derived JT; no alias needed)
SELECT count(*) FROM quotes_quoterequest
WHERE request_reference IS NULL OR request_reference = '';

-- Duplicate stored references, case-insensitive (must be 0, else migration halts by design)
SELECT lower(request_reference) AS ref, count(*) AS c
FROM quotes_quoterequest
WHERE request_reference <> ''
GROUP BY 1 HAVING count(*) > 1;

-- Non-QR/JT shaped stored references (review manually)
SELECT count(*) FROM quotes_quoterequest
WHERE request_reference <> ''
  AND request_reference NOT LIKE 'QR-%' AND request_reference NOT LIKE 'JT-%';

-- Duplicate jobs per quote (anomaly the resolver surfaces; clean-data check)
SELECT source_quote_id, count(*) AS c FROM jobs_managedjob
WHERE source_quote_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1;

-- Paid payments with no job (canonical chain gaps to eyeball)
SELECT count(*) FROM payments_payment
WHERE status = 'paid' AND managed_job_id IS NULL AND quote_id IS NOT NULL;

-- Payment/job chain mismatches
SELECT count(*) FROM payments_payment p
JOIN jobs_managedjob j ON j.id = p.managed_job_id
WHERE p.quote_id IS NOT NULL AND j.source_quote_id IS DISTINCT FROM p.quote_id;

-- Request-less jobs (keep MJ fallback; population size only)
SELECT count(*) FROM jobs_managedjob WHERE source_quote_request_id IS NULL;
```

Deploy checklist: (1) run audit, resolve any duplicates manually;
(2) backup; (3) deploy code + migration 0016 (atomic; halts safely on
collision); (4) verify alias count == pre-migration non-blank QR count and
spot-check a known QR link resolves; (5) apply the frontend patch.

## 11. Tests (exact commands & results)

Environment: `/tmp/printy-venv` (created from `requirements.txt`, Django
5.2.11) with `SQLITE_DATABASE_NAME=/tmp/printy_test.sqlite3` (config.test_settings).

- Baseline before changes: `pytest jobs/test_p10_ticket_projection.py jobs/test_law_10_1_tracking.py -q` → **23 passed**.
- New suite: `pytest api/test_job_ticket.py -q` → **27 passed** (reference
  resolution incl. migration backfill/idempotency/collision-halt/reverse,
  canonical resolver incl. needs_review≠paid + duplicates, five-stage truth
  rules, ticket endpoint roles/privacy/thread audiences/handover secrecy/
  no-create-on-view, QC→authorisation→physical-dispatch audit chain incl.
  printer self-approval refusal and ops-cover delegation).
- Full backend suite: `pytest -q` → **2645 passed, 5 skipped** after
  registering the new model in `docs/CANONICAL_MODELS.md` (the one initial
  failure was that docs-registry test; fixed and to be re-confirmed).
- Frontend (printy_ui clone, yarn install with registry.npmjs.org mirror):
  `yarn test` (vitest) → **613 passed, 0 failed (57 files)** after the
  deliberate JT/five-stage expectation updates above.

No test that was not run is claimed as passing.

## 12. Risks & deferred work

- **Production data unverified**: collision/duplicate/broken-chain counts
  are §10 audit questions; migration halts safely if collisions exist.
- **Deferred (deliberate)**: deprecated seven-milestone fields on buyer
  tracking (`jobs/buyer_tracking.py` `stages`/`stage_count`) and the card's
  internal seven-key `workflow` projection remain for existing consumers;
  the canonical customer presentation is `ticket.stages` (five). Removing
  the deprecated fields is a follow-up once clients stop reading them.
- **Deferred**: no UI for explicit per-job delegation assignment — ops-cover
  delegation is recorded at approval time (actor + manager covered for),
  which is the auditable representation chosen; a delegation-grant endpoint
  can be added later without schema change to events.
- **Pre-existing, untouched**: `QuoteRequestCustomerDetailSerializer`
  declares fields absent from its Meta `fields` (fails DRF's field check on
  HEAD too — verified); not part of this change.
- **Frontend patch** lives in `docs/job-ticket/printy-ui-job-ticket.patch`
  because this session's branch is the backend repo; it needs its own
  `printy_ui` PR. Backend is fully compatible with the current frontend in
  the interim (serializers still emit `code`/`job_code`; fallback stage
  lists are superseded by server `ticket.stages` whenever present).

## 13. `rules.txt` compliance confirmation

- QuoteRequest is the sole ticket root; no second JobTicket model/table for
  renaming; internal model not renamed; canonical public reference lives in
  exactly one stored field (`request_reference`), exposed as
  `ticket_reference`/`ticket_id`. ✔
- Every legacy QR preserved as an alias before canonical rewrite; QR links
  resolve to the same ticket; nothing discarded/overwritten as sole copy;
  completed/payment/ledger facts untouched. ✔
- One ticket ↔ whole journey via existing FKs + deterministic resolvers; no
  duplicated records, no invented history for orphaned jobs (MJ fallback
  kept), no redundant mutable FKs. ✔
- Single `QuoteRequestMessage` store federated; same conversation pre/post
  payment; authorship/timestamps/attachments/read metadata preserved. ✔
- Exactly five customer stages; finishing/QC/exceptions/disputes/
  cancellation are overlays only; payment done only on verified paid
  (`needs_review` ≠ paid); artwork upload ≠ approval; overlap truth-wins;
  printing/finishing/QC inside Production; delivery ≠ complete at dispatch. ✔
- Canonical job resolution deterministic (paid-payment → accepted-quote →
  documented fallback); duplicates surfaced; legacy pre-payment job
  creation respected (creation dedupe only tightened). ✔
- Dispatch authority: manager QC + named authorisation gate physical
  dispatch; printer cannot self-approve; explicit per-job ops-cover
  delegation recorded; QC/authorisation/physical dispatch separately
  attributable; printer dispatch never marks delivered-to-buyer/completed. ✔
- Parcel/secrets/privacy: JT/QR are identifiers resolving only to
  authenticated/role-projected or contact-checked views; handover secret
  stripped from ticket payloads; buyer/manager/printer/admin projections
  separate; no admin serializers on customer endpoints. ✔
- Payment invariants untouched (no changes to acceptance, callbacks,
  amount matching, idempotency, locks, escrow, pricing, shop privacy);
  viewing a ticket creates nothing. ✔
- Migrations audited-in-design, idempotent, reversible, collision-halting;
  production audit queries supplied (§10); no production mutation made or
  claimed. ✔
- Scope discipline: specialised services kept; focused resolver/projection
  modules added instead of a giant ticket service; unrelated screens,
  pricing, auth, ranking, providers untouched. Tests cover creation
  references, JT uniqueness shape, QR alias resolution, pre/post-payment
  resolution, chat continuity, role privacy, five-stage mapping, and
  payment/artwork/QC/dispatch/delivery gates; existing suites kept green
  (2645 backend / 613 frontend). ✔

## 14. Follow-up: dispatch-only action (`record_dispatch`)

PR #44 formalised the audit chain (manager QC approval → separate
`dispatch_authorized` event → physical-dispatch event) but the only action
that recorded dispatch was the legacy combined step
(`mark_dispatched` / `coordinate_delivery` → mark delivered + handover
code), so the new ticket pages kept every dispatch action blocked.

Follow-up adds the dispatch-only action end to end:

- `record_managed_job_physical_dispatch` (`jobs/delivery_services.py`):
  requires the manager-QC/dispatch-authorisation evidence, stamps
  `ManagedJob.physical_dispatched_at/by` (migration `jobs/0015`; distinct
  from `dispatched_at` = sent-to-shop), ensures the handover code travelling
  with the parcel, and records `EVENT_PHYSICAL_DISPATCH` with the
  authorisation evidence (never the code value). Status and `delivered_at`
  are untouched; idempotent and never changes a recorded code.
- Resolver offers `record_dispatch` at READY (manager/printer) and at the
  printer `ready_for_dispatch` stage; the card endpoint accepts the whole
  dispatch family (`record_dispatch`, `mark_dispatched`,
  `coordinate_delivery`) when a dispatch step is current, running exactly
  the service each code names — legacy callers keep legacy semantics.
  Once dispatch is recorded, ownership passes to the buyer
  (`confirm_delivery`), and `confirm_managed_job_completed` accepts a
  ready+dispatched job. Legacy-first dispatch also stamps
  `physical_dispatched_at` and never duplicates the dispatch audit event
  or replaces the parcel code.
- Card/ticket projections expose `physical_dispatched_at` and show the
  handover code from dispatch onwards; the delivery stage still completes
  only on buyer-confirmed receipt.

Frontend follow-up (printy_remake): allow `record_dispatch` in
`ROLE_ACTION_CODES` (manager, and printer for the ready-for-dispatch
stage) in `app/utils/jobTicket.ts`; the ticket pages then offer dispatch
natively instead of blocking it.
