# Backend evidence and source boundary

## Source boundary declaration

The permitted reference is the remote API repository `WillieIlus/printy_api`, branch `main`, commit [`13a629a6f4d6aea3a7698c70923923206d3553f7`](https://github.com/WillieIlus/printy_api/tree/13a629a6f4d6aea3a7698c70923923206d3553f7). This continuation verified the remote source via GitHub's repository/tree/blob API and used no local backend checkout as an evidence source. The local prototype is now an independent copy at `/home/user/printy-prototype`; no backend source files were modified.

**Process caveat:** before the stricter source boundary was applied, an earlier draft of this prototype and its first evidence note were created after local checkout files had been inspected. That was contrary to the boundary and means the original implementation history cannot honestly be described as remote-only. The prototype has since been relocated, and this evidence note has been regenerated from the permitted remote commit. The existing Printy frontend and live website were not inspected in the prior recorded work; no non-API Printy materials were consulted in this continuation. Treat earlier design choices as prototype decisions, not claims that they were derived solely from remote evidence.

## Remote files verified

- [`jobs/stage_mapping.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/jobs/stage_mapping.py) (`bc4d7fd4634d3a2306e1687678a577dbca2e5909`): describes a five-stage canonical projection (`quote_accepted`, `artwork_approval`, `production`, `qc`, `delivery`). Its status mapping and printer-progress/timestamp refinements are an API projection, not the product lifecycle for this prototype.
- [`payments/states.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/payments/states.py) (`8be1e4c36c95f4132323d8a42dcd6e04e285efca`): canonical buyer/manager payment states are `not_started`, `awaiting_confirmation`, `paid`, `failed`, `cancelled`, and `timed_out`. Only provider-confirmed `paid` is success; a sent push and uncertain/review status are not paid.
- [`jobs/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/jobs/models.py) (`8034c0e3096a4f959303b7b0c6a03b193e3b7b12`): `ManagedJob` holds operational context including source quote, assigned shop, stage/status, buyer delivery address and completion/handover fields. It also defines separate job assignment and payout records.
- [`quotes/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/quotes/models.py) (`da330d8f3ea22d3040c0b26075ad18d3de642e3f`): quote requests, manager assignment context, quote versions, internal financial splits and role-scoped messaging/visibility have separate records and concepts. This is not a one-to-one schema prescription for the prototype.
- [`api/permissions.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/api/permissions.py) (`e8092bd8bd2ec924e84367f322fd8e522fb6f415`): permissions include buyer ownership checks, shop-owner scoping and marketplace restrictions around printer details/raw pricing. Frontend role selection is not authorization.
- [`shops/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/shops/models.py) (`304497a30791d0b7581c2b6cc9ca8024c8e3fafb`) and [`accounts/models.py`](https://github.com/WillieIlus/printy_api/blob/13a629a6f4d6aea3a7698c70923923206d3553f7/accounts/models.py) (`843fe919d32b0f25dcd18092f284da53d2fa19d2`): shop and account/profile responsibilities are distinct; accounts carry multiple role/capability concepts, with manager verification and explicit client-manager relationship fields.

## Product implications and non-claims

- The stricter product brief governs this prototype: its customer-facing lifecycle is exactly six stages, **Quote → Artwork → Payment → Production → Quality Check → Delivery**. The extra Artwork step and macro labels are an explicit product choice, not a statement about the current API's five-stage projection.
- A buyer-facing payment action remains a simulation. Production does not begin until a simulated verified payment success; a pending request is never represented as paid.
- The prototype shows dispatch and buyer receipt confirmation as different facts. Neither mock data nor UI action proves a real courier handoff.
- Buyer views hide shop/printer identifiers and confidential quote economics. These client-side projections are demonstration privacy only; real authorization and serializer scoping must be implemented by the API.
- Assignment and pricing screens in this mock do not prove a production API operation exists. There is no API adapter, backend call, migration, endpoint, or external-service connection in this prototype.

## Evidence limits

This is a focused evidence snapshot, not a complete API contract or compatibility review. It does not assert that every current workflow, serializer or endpoint is represented. Re-check endpoint payloads, authorization, artwork gates, quote versions, payment outcomes, assignment, payouts, cancellations and delivery handover against the live repository before any separately authorized integration.
