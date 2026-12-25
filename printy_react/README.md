# Printy — independent product prototype

A locally simulated Nuxt 4 / Vue 3 prototype for Kenyan managed printing. It models the buyer, manager, printer, and administrator around one shared job record and the six product stages: **Quote → Artwork → Payment → Production → Quality Check → Delivery**. The visual system uses restrained Material-inspired interaction conventions—clear surface hierarchy, accessible touch targets, visible focus, legible status feedback—while retaining Printy's supplied color palette and an original operational layout.

## Source boundary and evidence

The permitted backend reference is the remote Printy API repository at commit [`13a629a6f4d6aea3a7698c70923923206d3553f7`](https://github.com/WillieIlus/printy_api/tree/13a629a6f4d6aea3a7698c70923923206d3553f7). A source-boundary process caveat matters: an earlier draft was produced after local checkout files had been inspected, contrary to the stricter boundary. This prototype has since been copied to an independent directory; during this continuation the backend evidence was regenerated from the permitted remote repository, with no local backend files read or changed. The existing Printy frontend and live website were not accessed in the recorded work. See [`docs/backend-evidence.md`](docs/backend-evidence.md) for exact references and the caveat, and [`docs/product-decisions.md`](docs/product-decisions.md) for simulation assumptions and unresolved integration decisions.

The API's current `jobs/stage_mapping.py` describes a five-stage projection. This prototype follows the supplied product brief's six-stage lifecycle and does not change or claim to replace the API workflow.

## Run locally

Requirements: Node.js 20+ and Yarn Classic or compatible Yarn.

```sh
yarn
yarn dev
```

Open the local URL printed by Nuxt. To create a production build:

```sh
yarn build
```

Nuxt is configured to bind to `0.0.0.0` for workspace previews.

## Demo accounts and role switch

Select **Explore the demo** from the home page. Choose Buyer, Manager, Printer, or Administrator and a fictional account. In the workspace header, the role selector changes the local demo view. This is intentionally labeled as a prototype control—not authentication or production security.

## Scenarios and reset

Open **Demo controls** in the workspace header and load a named journey:

- Successful order
- Quote revision
- Artwork correction
- Payment pending / failed
- Printer rejection
- Production delay
- Quality failure
- Delivery failure
- Cancelled request
- Multiple active jobs

The scenario selector restores the base fixture and focuses the selected job; switching roles re-contextualises to the same selected record. Use **Reset demo data** to restore original fixture records. Data is persisted in browser `localStorage` under `printy-prototype-state-v1`.

## Where things live

- `app/data/mock-data.json` — single interconnected fictional dataset and scenario presets.
- `app/types/domain.ts` — typed roles, records, and lifecycle.
- `app/stores/prototype.ts` — single persisted Pinia source of truth, role-scoped selectors, and shared records.
- `app/stores/auth.ts`, `jobs.ts`, `quotes.ts`, `payments.ts`, `notifications.ts` — small domain-facing Pinia stores that delegate to the shared source so features don't drift into separate mock datasets.
- `app/services/mock/workflow.ts` — asynchronous guarded workflow simulation; replace this boundary with API adapters in a later integration.
- `app/components/` — reusable workspaces, job details, quote experiences, and shared UI.
- `app/pages/` — Nuxt file-based public, authentication-demo, buyer, manager, printer, and admin routes.
- `app/assets/css/main.css` — replaceable typography token and Printy color system.
- `docs/` — backend evidence, product decisions, and this demo guide.

## Mock-service behavior

Actions validate the current role and stage, wait briefly, update shared records, append history, and create relevant local notifications. **Follow job** subscribes the open job view to shared local state; same-browser tabs sync mock record updates through `localStorage` and `BroadcastChannel`, allowing a buyer/manager/printer role demonstration to see changes without refreshing. This is local browser synchronization, not a live backend stream. Payment attempts, artwork versions, printer assignment, production activity, quality checks, delivery, and messages are simulated only. A simulated M-Pesa initiation remains pending until a separately simulated admin callback confirms or fails it. The interface does not call the production API, M-Pesa, email, SMS, file storage, print shops, or delivery services.

## Known limitations / future reconciliation

- The browser role switch and frontend data selectors are not security; backend authorisation must be authoritative.
- File choices produce mock file/version records and never upload actual bytes.
- “Demo admin callback” is a teaching control, not a real payment or reconciliation capability.
- Local data and job-follow synchronization are limited to this browser/device; there is no server push, websocket, or cross-device live tracking.
- The prototype demonstrates the supplied six-stage product direction. Reconcile exact transitions, roles, quote versioning, artwork gates, payment callback semantics, cancellation/refund policy, and delivery confirmation with current API contracts before integration.
- No production trust claims, SLAs, service guarantees, or real customer/shop data are included.

For a walkthrough, see [`docs/prototype-guide.md`](docs/prototype-guide.md).
