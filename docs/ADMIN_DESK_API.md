# Admin Desk API contract

This document lists the backend endpoints the Printy Admin Desk frontend uses
and the gaps filled so the desk can list and inspect every dashboard resource.

## Existing admin endpoints reused (no contract change)

| Purpose | Endpoint |
| --- | --- |
| Dashboard totals | `GET /api/dashboard/admin/` |
| Reporting (money, jobs, verifications) | `GET /api/admin/reporting/` |
| Manager verification list | `GET /api/admin/verifications/managers/?status=&search=&page=&page_size=` |
| Manager verification decision | `POST /api/admin/verifications/managers/<user_id>/decision/` |
| Shop verification list | `GET /api/admin/verifications/printers/?status=&search=&page=&page_size=` |
| Shop verification decision | `POST /api/admin/verifications/printers/<shop_id>/decision/` |
| Custody list | `GET /api/admin/custody/?status=&search=&page=&page_size=` |
| Custody release | `POST /api/admin/custody/<job_id>/release/` |
| Dispute list | `GET /api/admin/disputes/?search=&payout_hold=&page=&page_size=` |
| Dispute resolution | `POST /api/admin/disputes/<job_id>/resolve/` |
| Payout list | `GET /api/admin/payouts/?status=&role=&job=&waiting_reason=&mode=&search=&page=&page_size=` |
| Payout retry / approve | `POST /api/admin/payouts/<id>/retry/`, `POST /api/admin/payouts/<id>/approve/` |
| Needs-review payment list | `GET /api/admin/payments/needs-review/` |
| Payment review resolution | `POST /api/admin/payments/<id>/resolve-review/` |
| Payment recovery query | `POST /api/admin/payments/<id>/recover/` |
| Broker/partner active flag toggle | `POST /api/dashboard/admin/brokers/<user_id>/active/` |

List endpoints keep their legacy `{count, results}` shape when no `page` or
`page_size` is sent. When either is sent they return `{count, next, previous,
page, page_size, total_pages, results}`. This is additive; existing clients and
tests are unchanged.

## Read-only endpoints added to fill missing resource lists/details

All require an authenticated superuser (`IsAuthenticated` + `IsSuperUser`).

| Purpose | Endpoint |
| --- | --- |
| Users list (search, role/status/verification/date filters, pagination) | `GET /api/admin/users/` |
| User detail (profile, account, shops, requests, quotes, jobs, payments, payouts, audit) | `GET /api/admin/users/<id>/` |
| Shops list (search, verification/active/public/date filters, pagination) | `GET /api/admin/shops/` |
| Shop detail (profile, verification/setup, owner, managers, jobs, quotes, requests, audit) | `GET /api/admin/shops/<id>/` |
| Quote requests list (search, status/manager/shop/buyer/date filters, pagination) | `GET /api/admin/quote-requests/` |
| Quote request detail (items, attachments, snapshot, quotes, jobs, timeline) | `GET /api/admin/quote-requests/<id>/` |
| Quotes list (search, status/shop/request/creator/date filters, pagination) | `GET /api/admin/quotes/` |
| Quote detail (pricing split, items, payments, jobs, timeline, snapshots) | `GET /api/admin/quotes/<id>/` |
| Managed jobs list (search, status incl. `active`, payment/assignment/dispute/party/date filters, pagination) | `GET /api/admin/jobs/` |
| Managed job detail (admin fields, job card, money summary, custody, payments, payouts, files, events, audit) | `GET /api/admin/jobs/<id>/` |
| Payments list (search, status/method/job/quote/payer/date filters, pagination) | `GET /api/admin/payments/` |
| Payment detail (payment fields, STK requests, custody, job, refund state, payouts, related payments, audit) | `GET /api/admin/payments/<id>/` |
| Payout detail | `GET /api/admin/payouts/<id>/` |
| Dispute detail (dispute row, job card thread, money summary, custody, files, events, audit) | `GET /api/admin/disputes/<job_id>/` |
| Manager verification detail | `GET /api/admin/verifications/managers/<user_id>/` |
| Shop verification detail | `GET /api/admin/verifications/printers/<shop_id>/` |

All list endpoints return `{count, next, previous, page, page_size, total_pages, results}`.

## Remaining backend gaps (not simulated in the UI)

- No endpoint to activate/deactivate a general user account or edit account
  fields. Only the broker/partner active flag toggle exists.
- No admin mutation endpoints for quote requests, quotes or managed jobs. Job
  card next-action explicitly refuses admin callers; job progress is read-only
  for the desk.
- No payment refund recording endpoint. The payment detail shows the job's
  refund state read-only.
- No payout creation/cancellation endpoint. Only retry of failed payouts and
  approval of needs-review payouts exist.
- No uploaded verification documents or full application form endpoint.
  Verification detail shows profile fields, setup status and the audit history.
- No separate custody detail endpoint; custody details are composed on the
  managed job detail page.
- Canonical payment lists exclude cashier `MpesaPayment` rows. Those are only
  exposed through `/api/admin/payments/needs-review/`.
