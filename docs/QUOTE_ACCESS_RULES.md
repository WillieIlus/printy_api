# Quote Marketplace — Access Rules

Clear permission rules to prevent quote data leaking across shops/customers.

> **Scope:** sections 1–6 describe the legacy marketplace permission classes
> and querysets. The newer JT ticket endpoint has its own access contract in
> section 7; it must not be implemented by broadening the legacy buyer querysets.

---

## 1. Customers

| Resource | Who Can Access | Restrictions |
|----------|----------------|---------------|
| **Quote requests** | Creator only (`created_by=user`) | List, retrieve, update (draft), submit, accept, cancel |
| **Quote request items** | Creator only | List, create, update, delete (draft only) |
| **Sent quotes** | Via own quote request only | Shops send quotes; customer sees them in quote request detail |
| **Jobs** | Jobs from own accepted quotes | `GET /jobs/?as_customer=1` — read-only |

**Rule:** Customers never see other customers' quote requests or quote responses.

---

## 2. Shops

| Resource | Who Can Access | Restrictions |
|----------|----------------|---------------|
| **Incoming requests** | Shop owner only | `/shops/<slug>/incoming-requests/` — list, retrieve, send-quote, mark-viewed, decline |
| **Sent quotes** | Shop owner only | List, retrieve, revise, create-job |
| **Jobs** | Shop owner only | Full CRUD; `?shop=<slug>` requires ownership |

**Rule:** Shops only see incoming requests for their shop. `?shop=<slug>` is ignored unless user owns that shop (or is staff).

---

## 3. Shared / Jobs

| Role | List | Retrieve | Create | Update | Delete | Processes |
|------|------|----------|--------|--------|--------|------------|
| **Shop owner** | ✓ (own shop) | ✓ | ✓ | ✓ | ✓ | ✓ |
| **Customer** | ✓ (`?as_customer=1`) | ✓ | ✗ | ✗ | ✗ | Read only |
| **Other** | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |

**Rule:** Accepted jobs visible to both shop and customer. Only shop can create/update/delete.

---

## 4. Admin / Staff

| Behavior |
|----------|
| Staff can access any quote request, sent quote, incoming request, or job |
| Staff can use `?shop=<slug>` to access any shop's production data |
| Staff bypass is applied in `IsQuoteRequestBuyer`, `IsQuoteRequestSeller`, `IsQuoteOwner`, `IsJobCustomerOrShopOwner` |

---

## 5. Permission Classes

| Class | Use | Object Check |
|-------|-----|--------------|
| `IsQuoteRequestBuyer` | Customer quote requests | `obj.created_by_id == user.id` |
| `IsQuoteRequestItemBuyer` | Quote items | `obj.quote_request.created_by_id == user.id` |
| `IsQuoteRequestSeller` | Incoming requests | `obj.shop.owner_id == user.id` |
| `IsQuoteOwner` | Sent quotes | `obj.shop.owner_id == user.id` |
| `IsJobCustomerOrShopOwner` | Jobs | Shop owner OR `quote.quote_request.created_by_id == user.id` |

---

## 6. Fixes Applied

| Gap | Fix |
|-----|-----|
| **`_get_shop_from_request`** | When `?shop=<slug>` provided, verify user owns shop (or is staff). Previously any user could access another shop's jobs. |
| **Quote request items** | Restricted to buyer only. Shops use `/shops/<slug>/incoming-requests/` for their view. |
| **Customer job visibility** | Added `GET /jobs/?as_customer=1` for customers to see jobs from their accepted quotes. |
| **Job write actions** | Customers can only read jobs; create/update/delete/processes restricted to shop owner. |
| **ProductionOrderWriteSerializer** | `_get_shop_from_request` now verifies ownership when creating jobs without `quote`. |

---

## 7. Job Ticket endpoint (current guest contract)

`GET /api/tickets/<reference>/` is a separate read-only projection, not an
extension of the legacy creator-only quote-request queryset.

- Authenticated staff, managers, buyers, printers and admins use the existing
  role predicates in `api/ticket_views.py`; an authenticated stranger gets
  403 for a known ticket.
- A signed-out caller may read only a guest-created request (no `created_by`,
  `on_behalf_of`, or `created_by_manager` account link) after supplying the
  stored `phone` or `email` query parameter. Local and international phone
  forms are accepted. The response uses the buyer projection with `user=None`.
- Unknown references, missing/wrong contacts, and anonymous attempts to read
  account-backed tickets all return the same generic 404. A public reference
  alone never grants access.
- Ticket lookups are rate-limited per trusted IP and per reference.

The account-scoped `for_buyer`, `for_buyer_or_seller`, and item querysets in
`core/querysets.py` intentionally remain account-only. Guest ticket access is
enforced by the endpoint's contact check, not by making those querysets public.
