# Account phone verification (optional, and paused by default)

**Current policy: verification is NOT required for payouts.** A manager or shop
owner is paid on any valid M-Pesa number saved on their profile, proven or not,
so money moves now. This is the `PAYOUT_REQUIRE_VERIFIED_PHONE` setting and it is
**off by default**:

```python
UserProfile.phone_normalized   # 2547XXXXXXXX  <-- what a payout actually needs
UserProfile.phone_verified_at  # optional; only checked when the policy is on
```

What still blocks a payout (visible as `waiting_reason` on
`GET /api/admin/payouts/` and in the job's money summary):

| Reason | Meaning |
| --- | --- |
| `recipient_phone_missing` | no phone saved on the account |
| `recipient_phone_invalid` | the saved value is not a usable `2547…` / `2541…` MSISDN |
| `recipient_phone_unverified` | only when `PAYOUT_REQUIRE_VERIFIED_PHONE=true` |
| `recipient_cannot_receive_payouts` | role/override lacks `can_receive_payouts` |

Set `PAYOUT_REQUIRE_VERIFIED_PHONE=true` later to restore the strict gate — that
only makes sense once `PHONE_OTP_ENABLED=true` (so people can prove a number) or
ops verify numbers by hand.

## Shipping state: the SMS flow is paused by default

Each verification code is a **billable** Africa's Talking message, so the
self-service flow ships **off**: `PHONE_OTP_ENABLED` is unset/false unless you
explicitly set it to `true`.

While it is paused:

- `POST /api/auth/phone/request-code/` and `/api/auth/phone/verify/` answer
  `503 {"code": "otp_paused"}` — no OTP row is created, no SMS is sent, nothing
  is billed;
- an account that is already verified still gets the truthful
  `200 {"already_verified": true}`, and an account with no number still gets
  `400 no_phone`;
- numbers are verified by staff only:
  `python manage.py verify_profile_phone --email …` or the UserProfile admin
  actions (see the runbook below) — neither sends a message.

Turn it on when the SMS budget is approved:

```bash
# in .env, then restart gunicorn
PHONE_OTP_ENABLED=true
```

Pausing this flow does **not** stop the two older SMS paths — a manager sharing
a client link, and the client-link OTP on `/api/client-links/…/otp/` — from
sending. Those are governed by `MESSAGE_PROVIDER` alone: `stub` sends nothing
and fails closed in production, `africastalking` bills per message.

## Prerequisite: a real SMS provider

Codes are delivered through `clients.services.messaging`, i.e. `MESSAGE_PROVIDER`
(`africastalking`, or `stub`). In production the stub **never sends**: the OTP
request answers `503 message_not_sent`, and the same is already true of every
client-link OTP. `manage.py check --deploy` warns with `printy.W904` when
`DEBUG=False` and the provider is not `africastalking`.

Until the SMS account is live, verify numbers with the staff override below —
otherwise self-registered managers and printers can never reach a payout.

## The three ways a number gets verified

None of these is required for a payout today (see the policy above); they exist
so a number *can* be proven, and so the strict policy can be switched back on.

| Path | Who | Proves ownership? | Costs an SMS? |
| --- | --- | --- | --- |
| `POST /api/auth/phone/request-code/` → `POST /api/auth/phone/verify/` | The account holder | **Yes** — a one-time code goes to the number itself | Yes (paused by default) |
| Admin action *Phone: mark selected numbers as verified* / `manage.py verify_profile_phone` | Printy staff, after a call-back or a receipt in the person's name | No — a deliberate human override, logged | No |
| Claiming a manager-created client invite (`claim_client_invite`) | Clients onboarded by a manager | No — the manager typed the number; this pre-dates the OTP flow | No |

Every other write of `UserProfile.phone` — sign-up, `PATCH /api/auth/me/`, the
manager profile form, the M-Pesa "save this number" helper, and the Django admin
phone field — stores the number **unverified**. Changing to a different number
always clears an existing stamp: proof of owning the old number says nothing
about the new one. Re-saving the same number keeps it.

## Self-service flow

```http
POST /api/auth/phone/request-code/          (authenticated, no body)
503 {"code": "otp_paused"}        # PHONE_OTP_ENABLED is off (the default)
200 {"detail": "We sent a verification code to your phone.",
     "code": "otp_sent", "phone_masked": "25471***78",
     "expires_at": "…", "resend_cooldown_seconds": 60}
200 {"code": "already_verified", "already_verified": true, …}   # no SMS sent
400 {"code": "no_phone"}          # add a phone first
409 {"code": "phone_in_use"}      # verified on another Printy account
429 {"code": "otp_throttled"}     # inside OTP_RESEND_COOLDOWN_SECONDS
503 {"code": "message_not_sent"}  # SMS provider down; nothing was sent
```

```http
POST /api/auth/phone/verify/   {"code": "123456"}
200 {"detail": "Phone verified.", "code": "phone_verified",
     "is_phone_verified": true, "phone_masked": "25471***78"}
400 {"code": "otp_invalid" | "otp_expired" | "no_phone"}
409 {"code": "phone_in_use"}
429 {"code": "otp_locked"}        # too many attempts; request a new code
```

Behaviour worth knowing:

- The number is always taken from the profile. A caller cannot ask Printy to
  send codes to arbitrary numbers.
- Codes are stored hashed (Django password hashers), expire after
  `OTP_TTL_MINUTES` (default 10), lock after `OTP_MAX_ATTEMPTS` (default 5), and
  resends are throttled by `OTP_RESEND_COOLDOWN_SECONDS` (default 60) plus the
  per-IP `auth_phone_otp_request` scope (5/hour).
- Challenges carry their own purpose (`profile_phone`), so an OTP requested to
  act on a quote link can never verify an account phone, and vice versa.
- Delivery goes through the configured `MESSAGE_PROVIDER` (Africa's Talking).
  A failed send returns 503 and **never** stamps the number. A manager-message
  opt-out does not block someone verifying their own line.
- `CLIENT_OTP_ECHO=true` (local/test only) adds `code_debug` to the response so
  a developer can finish the flow without a real SMS. Never enable it in
  production.

## Staff override (ops runbook)

When a manager or printer verifies their number over a call, or the payout must
go out before they can complete the OTP:

```bash
cd ~/apps/printy_api && source env/bin/activate

# see what would change
python manage.py verify_profile_phone --email shop@example.com --dry-run

# verify (or --clear to remove verification)
python manage.py verify_profile_phone --email shop@example.com
python manage.py verify_profile_phone --phone 0712345678
python manage.py verify_profile_phone --user-id 42 --clear
```

The same override exists in Django admin → *User profiles* → select rows →
*Phone: mark selected numbers as verified* / *Phone: clear verification*. Both
refuse a number that is already verified on a different account (the database
enforces `accounts_profile_verified_phone_unique`), and both are logged.

## Diagnosing stuck payouts

Fastest check — a dry run prepares the rows and says, per payout, whether it
would send and why not (it never contacts Daraja):

```bash
python manage.py run_auto_payouts --dry-run
```


```bash
python manage.py shell -c "
from django.db.models import Count
from jobs.models import ManagedJobPayout as P
print(list(P.objects.values('status','waiting_reason').annotate(n=Count('id')).order_by('-n')))
"
```

- `recipient_phone_missing` / `recipient_phone_invalid` → the account has no
  usable number: the person updates their phone in the app, or ops fixes it.
- `recipient_phone_unverified` → only appears while
  `PAYOUT_REQUIRE_VERIFIED_PHONE=true`; then they use the OTP flow or ops uses
  the override above.
- `payment_not_verified`, `lateness_hold`, `dispute_open`, `job_not_completed`
  → the job itself is not payable yet; nothing to do with the phone.
- `recipient_cannot_receive_payouts` → capability off (role/`capability_overrides`).
- `needs_review` reasons → see `docs/DARAJA_PRODUCTION_CHECKLIST.md`.

## "This phone number is already verified on another Printy account"

The database allows a number to be verified on **one** account only
(`accounts_profile_verified_phone_unique`), and both the OTP flow and the staff
override honour it. The usual cause is a manager who typed a shop owner's or
relative's number into a client invite: claiming that invite stamped the number
verified on the client account (the invite path proves nothing about ownership).

Fix it in this order:

```bash
# 1. find the account that owns the number
python manage.py shell -c "
from accounts.models import UserProfile
for p in UserProfile.objects.filter(phone_normalized='254712345678'):
    print(p.user_id, p.user.email, p.user.role, p.phone_verified_at)
"

# 2. clear the wrong stamp (the number itself stays on that profile)
python manage.py verify_profile_phone --user-id <client-id> --clear

# 3. verify the account that should own it
python manage.py verify_profile_phone --user-id <shop-owner-id>
```

Deleting the phone from the wrong profile works too, but clearing verification
is enough and keeps the client's contact details intact.

## Related

- `docs/DARAJA_PRODUCTION_CHECKLIST.md` — full payout eligibility, B2C settings,
  cron scheduling, go-live checks.
- `docs/env_vars.md` — every `AUTO_PAYOUT_*`, `MPESA_B2C_*` and OTP throttle
  variable.
- `scripts/printy.cron` / `scripts/install_cron.sh` — the `run_auto_payouts`
  schedule (and `mpesa_recover_payments`).
