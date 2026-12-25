# Product decisions and assumptions

## Backend-supported evidence (remote API commit 13a629a6f4d6aea3a7698c70923923206d3553f7)

- Backend account roles/capabilities and manager-profile/client relationship fields are present in [`accounts/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/accounts/models.py); actor ownership and shop-scoped permission checks are present in [`api/permissions.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/api/permissions.py).
- Quote requests, quote versions and internal financial-split records are modeled separately in [`quotes/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/quotes/models.py); managed jobs, assignments, payout and delivery/handover context appear in [`jobs/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/jobs/models.py).
- [`payments/states.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/payments/states.py) distinguishes not-started, awaiting-confirmation, paid, failed, cancelled and timed-out outcomes. Only provider-confirmed `paid` is success; uncertain review states are not success.
- [`jobs/stage_mapping.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/jobs/stage_mapping.py) defines an existing five-stage canonical API projection. The prototype's six-stage presentation is required by the product brief and is a UI-level product direction, not a claim about the current API.
- More scope caveats and file-level hashes are recorded in [`backend-evidence.md`](backend-evidence.md). The earlier local-inspection process caveat is disclosed there; do not interpret this note as proof the initial implementation was researched remote-only.

## Business rules (from the supplied product brief)

- Six canonical stages: Quote → Artwork → Payment → Production → Quality Check → Delivery.
- A buyer's customer relationship is mediated by their manager; printers do not message buyers directly.
- Buyers do not see printer identity, raw shop cost, manager markup or internal platform economics.
- Quote approval precedes order progression; approved artwork gates payment; confirmed payment gates production; quality approval gates dispatch; receipt confirmation gates completion.
- Returning buyers retain continuity with their established manager where applicable.

## Prototype simulation

- All records, account switching, uploads, messages, M-Pesa states, shop assignment, production events, quality inspection, delivery/handover, notifications, admin interventions and persistence are local mock behavior.
- Job following uses local reactive state plus browser storage/BroadcastChannel synchronization between tabs. It is not server push, a websocket, or cross-device tracking.
- Material-inspired conventions (clear hierarchy, surfaces, accessible touch targets, focus and state feedback) are adapted to the supplied palette and original Printy layout; no Material UI template or component library is copied.
- Payment references and example turnaround dates are fictional; no actual transaction, upload, printer assignment or delivery occurs.
- The seeded account users and shops are fictional demonstration data.
- Scenario presets load named local journeys; actions update shared browser state.
- Because a small prototype cannot safely encode all production backend policies, action visibility is a demonstration of intended role boundaries only.

## Proposed improvement / requires validation

- The fully unified six-stage customer lifecycle is a product experience proposal relative to the API's current five-stage projection.
- Consistent next-action summaries across each role and a scenario selector are prototype conveniences, not assumed API endpoints.
- The detailed manager quote-revision and buyer artwork/payment sequence should be reconciled with current endpoint contracts and workflow tests during future integration.
- No claim is made that public manager directory choices, guarantees, SLA commitments, escrow protections, or trust/verification metrics exist.
