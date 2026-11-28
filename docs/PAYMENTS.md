# Payments

How CraftLaunch takes money from customers through Razorpay: the 50/50 payment
workflow, how every payment is verified, how the project's state follows the money,
and how to set the whole thing up and operate it.

This is the working guide. The reasoning behind the design lives in
[`ARCHITECTURE.md`](ARCHITECTURE.md) (the Part 6 and Part 7 sections); the
Razorpay-specific facts below come from Razorpay's own documentation, linked under
[Sources](#sources).

**Contents**

1. [The model on one page](#1-the-model-on-one-page)
2. [Set up Razorpay in Test Mode](#2-set-up-razorpay-in-test-mode)
3. [Environment variables](#3-environment-variables)
4. [Webhooks](#4-webhooks)
5. [The payment lifecycle](#5-the-payment-lifecycle)
6. [The 50/50 calculation](#6-the-5050-calculation)
7. [Security rules](#7-security-rules)
8. [Reconciliation and manual review](#8-reconciliation-and-manual-review)
9. [API reference](#9-api-reference)
10. [The payment-event ledger](#10-the-payment-event-ledger)
11. [Going live](#11-going-live)
12. [Troubleshooting](#12-troubleshooting)
13. [What this deliberately does not do](#13-what-this-deliberately-does-not-do)
14. [Sources](#sources)

---

## 1. The model on one page

**Razorpay and the backend decide. The browser only asks.**

Nothing the browser sends — a "success" callback, a status, an amount — is believed.
The backend works out what a project owes from its own records, asks Razorpay what
actually happened, and records only what it has verified.

```
 Customer's browser                 CraftLaunch backend                    Razorpay
 ------------------                 -------------------                    --------
 "Pay Now"  ------------------->    amount from the price snapshot
                                    create order  ---------------------->  order (amount in paise)
            <-------------------    order id + public Key ID
 Razorpay Checkout opens (script from checkout.razorpay.com) -----------> customer pays
            <------------------------------------------------------------  order id, payment id, signature
 the three strings ------------>    1. check the signature (key secret)
                                    2. fetch the payment from Razorpay:
                                       same order? same amount? same currency? captured?
                                    3. only then: record it, settle it
                                                                           Razorpay calls the webhook, too:
                                    same checks, same settlement  <------  payment.captured, ...
 "Check status" / background
 refresh -------------------->      asks Razorpay directly, same settlement
```

There are three ways the backend can learn that a payment succeeded — the checkout
verification, the webhook, and a status refresh — and they are deliberately **one state
machine**: each one validates what is specific to its channel, then hands a validated
observation to the same settlement code. Whichever arrives first records the payment;
the others find it recorded and change nothing. A payment is never counted twice.

The money follows a two-step workflow:

| Phase | Amount | Payable when | When it is verified |
|---|---|---|---|
| **Advance** | 50% of the agreed price | The project has been accepted and is under way (status accepted, in progress, waiting for the customer, revision requested or ready for delivery) | The project becomes eligible to start work, through the existing project state machine |
| **Final** | The agreed price minus everything already verified as paid | The project is ready for delivery or delivered, and the advance is verified | With the delivery on record and the balance at zero, the project completes |

The customer is shown one of nine payment states per phase, decided by the backend
(see [Display states](#52-what-the-customer-is-shown)). "Paid" appears only after the
backend has verified the money.

---

## 2. Set up Razorpay in Test Mode

Test Mode lets you run the whole flow without moving real money.

**1. Switch the Razorpay Dashboard to Test Mode.** Razorpay says its Test Mode API keys
"only process simulated transactions — no real money moves".

**2. Generate Test Mode API keys.** In the Dashboard, go to *Account & Settings → API
Keys* (under *Website and app settings*), choose **Test** as the mode and generate a key.
Afterwards only the **Key Id** stays visible on the Dashboard, not the Key secret —
Razorpay's instruction is to download and save the keys securely. Test Mode keys need no
website to be added. A Test key id starts with `rzp_test_`.

**3. Prepare the backend.** Copy `backend/.env.example` to `backend/.env` and, if you
want the Razorpay credentials bootstrapped from the environment, set
`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` and `RAZORPAY_WEBHOOK_SECRET`
([details](#3-environment-variables)). They are optional: everything can be entered in
the admin screen instead. Then:

```bash
cd backend
python manage.py migrate
python manage.py runserver
```

**4. Configure payments in the app.** Sign in as an admin and open **Integrations →
Payment Settings** in the admin sidebar (`/admin/payment-settings`):

| Field | Value |
|---|---|
| Key ID | the Test key id (`rzp_test_…`) |
| Mode | Sandbox (Sandbox takes a `rzp_test_` key; Live takes a `rzp_live_` one, and the form refuses a mismatch) |
| Key secret | the Test key secret (write-only: it is never shown again) |
| Webhook secret | the secret you choose in step 5 below (also write-only) |
| Currency | the currency packages are priced and charged in (default INR) |

Use **Test Connection** to check the keys, then tick **Enable payment gateway**. To make
payment a *requirement* — work cannot start before the advance is verified, and a
delivery cannot be accepted before the final payment is — also turn on **Payments** in
**Site Configuration → Feature Flags**. (With that flag off nothing is gated, exactly as
before payments existed.)

**5. Register the webhook** — see [Webhooks](#4-webhooks). You can do your first test
payment before this: the checkout verification and the *Check status* button work
without it, and the webhook is then the second, independent way the payment is
confirmed.

**6. Make a test payment.** As a customer, open a project that has been accepted, go to
its *Payments* page and pay the advance. Razorpay publishes the test card, UPI and
net-banking details for Test Mode on its
[test details page](https://razorpay.com/docs/payments/payments/test-card-details/);
they are deliberately not copied here, because Razorpay may change them.

**7. Check the result.** The phase shows **Paid**; the project shows "Advance paid";
the admin *Payments* screen lists the payment; and the payment-event ledger (Django
admin → *Payment events*) shows the order, the signature check, the verification and
the capture.

---

## 3. Environment variables

### Backend (`backend/.env`, see `backend/.env.example`)

| Variable | Required | What it does |
|---|---|---|
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` | No | **Bootstrap only.** Copied into the `PaymentConfiguration` row the first time `migrate` runs on a fresh database (migration `configuration/0003_seed_razorpay_from_env`), with the gateway left **disabled**. After that nothing reads them: every Razorpay call uses the admin-editable, encrypted database row, so switching between Test and Live needs no redeploy. |
| `CONFIGURATION_ENCRYPTION_KEY` | Production: set it explicitly | A Fernet key that encrypts the Razorpay key secret and webhook secret (and the other configuration secrets) at rest. Generate one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. If unset, a key is derived from `DJANGO_SECRET_KEY` — fine for development, but rotating the secret key would then make every stored secret unreadable. Changing this key later has the same effect: re-enter the secrets in *Payment Settings*. Back it up like any other secret. |
| `DJANGO_DEV_EXTRA_ALLOWED_HOSTS` | No (dev only) | Extra hostnames Django accepts in development, **added to** `localhost`, `127.0.0.1` and `[::1]`. Needed only to receive a webhook through a tunnel ([see below](#44-test-webhooks-on-your-own-machine)). Deliberately not the production `DJANGO_ALLOWED_HOSTS`, so a `.env` copied from the example cannot lock localhost out. |
| `DJANGO_ALLOWED_HOSTS` | Production: yes | Must include the API host Razorpay will call. |
| `NUM_PROXIES` | Production: set it | How many reverse proxies sit in front of Django (default 1). The webhook's rate limit is keyed by the caller's address, which is only read correctly when this matches your setup. |
| `REDIS_URL` | Production: yes | The shared cache that rate-limit counters live in. Without it each worker counts on its own. |

The Razorpay **Key ID** is not a secret and is returned to the browser with each order
(Checkout needs it). The **key secret** and **webhook secret** never leave the backend:
they are stored encrypted, accepted by the settings API as write-only fields, and
absent from every response and log line (there are tests for each).

### Frontend (`frontend/.env.local`, from `frontend/.env.example`)

| Variable | What it does |
|---|---|
| `NEXT_PUBLIC_API_URL` | Where the browser finds the API. |
| `NEXT_PUBLIC_SITE_URL` | The site's own public URL. |

There is **no Razorpay variable in the frontend**, on purpose. The only external
script the payment screens load is `https://checkout.razorpay.com/v1/checkout.js`, and
the Key ID it needs arrives with each order from the backend.

---

## 4. Webhooks

### 4.1 What to register

In the Razorpay Dashboard (in Test Mode while testing): *Account & Settings →
Webhooks* (under *Website and app settings*) → add a webhook.

| Setting | Value |
|---|---|
| Webhook URL | `https://<your-api-host>/api/payments/webhook/` — **with** the trailing slash |
| Secret | Any long random string. Razorpay calls the secret optional; **this app requires it** and rejects every delivery while none is configured. It is *not* the API key secret. Enter the same string in *Payment Settings → Webhook secret*. |
| Alert email | An address someone reads: Razorpay uses it for failure and deactivation notices. |
| Active events | `payment.authorized`, `payment.captured`, `payment.failed`, `refund.created`, `refund.processed`, `refund.failed`, and optionally `order.paid` |

In Test Mode Razorpay asks for a default OTP when you create, edit or delete a webhook.
The value is printed on Razorpay's
[webhook setup page](https://razorpay.com/docs/webhooks/setup-edit-payments.md), so it
is not repeated here.

### 4.2 What the endpoint does

`POST /api/payments/webhook/` has no login — the **signature is the authentication**.

1. Reads the **raw request body** (the signature is over the exact bytes Razorpay sent;
   re-serialising parsed JSON would break it) and the `X-Razorpay-Signature` and
   `X-Razorpay-Event-Id` headers. A body that is not UTF-8, or an event id that is
   missing or over-long, is refused.
2. If that event id has **already been processed**, acknowledges it with `200` and does
   nothing else — the cheapest check comes first. (It adds a `WEBHOOK_DUPLICATE` ledger
   entry only when the delivery's signature is genuine, so a stranger replaying a known
   event id cannot write ledger rows.)
3. Refuses every delivery while **no webhook secret is configured**, and any delivery
   whose signature does not verify: HMAC-SHA256 of the raw body under the webhook
   secret, compared in constant time. A delivery that fails verification leaves only a
   note that one with that id failed — not its event type, not its body.
4. Only then parses the body, and records the delivery (`WebhookEvent`, unique on the
   event id) *before* processing it, so a handler that fails still leaves a record of
   the attempt.
5. Processes it **once**: under a lock on that row, with the "processed" mark written in
   the same transaction as the handler's effects. A concurrent duplicate waits on the
   lock, finds the event processed, and changes nothing.
6. For a payment event, checks that the order named in the event is one of ours and that
   its amount and currency match the order, then hands the observation to the same
   settlement code as the checkout verification
   ([section 5.3](#53-three-channels-one-state-machine)).

What it handles:

| Event | Effect |
|---|---|
| `payment.authorized` | Recorded as authorized: the customer sees "Verification pending" until Razorpay captures it |
| `payment.captured` | Settled — recorded as paid, after the amount and currency check |
| `payment.failed` | The attempt is always kept, as a failed transaction and a ledger entry. The payment itself moves to Failed (so the customer can try again) only when this is the **latest** order's failure and the payment is not already paid — a late failure never un-pays anything |
| `refund.created`, `refund.processed`, `refund.failed` | The refund is recorded against the payment it belongs to (one started in Razorpay's Dashboard is recorded too), and a processed refund moves the payment to Partially refunded or Refunded. A refund for a payment this app has no record of is noted in the ledger and acknowledged, not retried. This app does not *start* refunds |
| `order.paid` | Acknowledged only. `payment.captured` is what the app acts on |
| anything else | Recorded as "unhandled"; acknowledged with `200` |

An amount or currency that differs from the order is never settled: it is recorded as a
mismatch and the payment is flagged for review
([section 8](#8-reconciliation-and-manual-review)).

Responses:

| Status | When |
|---|---|
| `200 {"status": "ok"}` | Processed, a duplicate, or a recognised-but-ignored event |
| `400` | No event id, an over-long one, a body that is not UTF-8, no webhook secret configured, or a signature that does not verify. (An event id that was already processed gets `200` before the signature is looked at, and changes nothing.) |
| `429` | More than 300 deliveries a minute from one address — a generous ceiling that bounds a flood of forged requests while leaving room for Razorpay's bursts and retries |
| `500` | A handler failed. The error is saved on the `WebhookEvent` row and Razorpay's retry will process it again |

Razorpay treats **any non-2xx** response — including these 400s — as a failed delivery.
That is the right outcome for a real delivery that cannot be verified: it means this
server's webhook secret does not match the Dashboard's, and the retries, the eventual
deactivation and the alert email are how someone finds out.

### 4.3 Razorpay's delivery rules (what to design for)

From Razorpay's documentation:

- **Respond with a 2xx quickly.** A server that fails to respond within **5 seconds**
  counts as a failed delivery. The handler here does verification and database writes
  only — it never calls out to Razorpay while handling a webhook.
- **Retries.** A failed delivery is retried with exponential backoff for **24 hours**
  after the event was created. If deliveries keep failing for 24 hours the webhook is
  **disabled** and Razorpay emails the alert address; you must re-enable it in the
  Dashboard once the cause is fixed.
- **Duplicates happen.** The same event can arrive more than once; Razorpay's
  `x-razorpay-event-id` header is unique per event, and is what the idempotency above
  is keyed on.
- **Order is not guaranteed.** The settlement code does not depend on it — a late
  `payment.failed` cannot undo a recorded capture, a late `refund.created` never rolls
  back a refund that has already finished, and a refund only ever moves forward (two
  contradictory final outcomes are flagged for review, not overwritten).
- **Public URL.** Webhooks can only be delivered to public URLs; Razorpay recommends
  HTTPS. If you restrict inbound traffic, Razorpay's checklist says to allow its
  webhook IP addresses (see its documentation for the current list).
- **Rotating the secret.** Razorpay notes that an older request retried after a rotation
  needs the old secret to validate. This app keeps a single webhook secret, so rotate at
  a quiet moment, then check *Webhook events* for failures and run `reconcile_payments`
  ([section 8](#8-reconciliation-and-manual-review)) to catch up on anything missed.

### 4.4 Test webhooks on your own machine

Razorpay cannot reach `localhost`: webhook delivery needs a public URL. Its documentation
suggests creating a tunnel to your local machine (it names `zrok`) and warns that many
common tunnelling services — including the `ngrok.io` and `loca.lt` domains — are
blocked as webhook URLs. Any tunnel that gives you a public hostname the Dashboard
accepts will do.

1. Run the backend (`python manage.py runserver`, port 8000).
2. Expose **port 8000** through the tunnel — the Django API itself, not the Next.js
   dev server. (The dev server's `/api` proxy exists for the browser. In a local test of
   this repository's configuration, the Next.js 16.2.11 proxy dropped the trailing slash
   from the requests it forwarded, and this endpoint needs the slash — so don't route
   Razorpay through it.) In GitHub Codespaces, set port 8000's visibility to **Public**
   in the *Ports* tab and use the forwarded address shown there (it looks like
   `<codespace-name>-8000.app.github.dev`). Whether Razorpay's Dashboard accepts a given
   hostname is Razorpay's decision — if it refuses one, use another tunnel.
3. Let Django accept the tunnel's hostname. In `backend/.env`:

   ```
   DJANGO_DEV_EXTRA_ALLOWED_HOSTS=<tunnel-host>
   ```

   (Hostname only, no `https://`; comma-separate several.) Restart `runserver`. A
   request from an unlisted host is refused with `Invalid HTTP_HOST header` — the log
   line names the exact host to add.
4. Register `https://<tunnel-host>/api/payments/webhook/` in the Dashboard in Test Mode
   ([above](#41-what-to-register)) with the secret you saved in *Payment Settings*.
5. Make a test payment. In Django admin, *Webhook events* shows each delivery
   (signature verified, processed, any error) and *Payment events* shows what the
   payment did.

**Without any tunnel** you can still exercise the endpoint yourself by signing a body
with your webhook secret:

```bash
BODY='{"event":"payment.authorized","payload":{}}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$RAZORPAY_WEBHOOK_SECRET" | sed 's/^.* //')
curl -i -X POST http://localhost:8000/api/payments/webhook/ \
  -H "Content-Type: application/json" \
  -H "X-Razorpay-Event-Id: evt_local_1" \
  -H "X-Razorpay-Signature: $SIG" \
  --data-binary "$BODY"
```

You should get `200` and `{"status":"ok"}`. Sending the same request again gets `200`
plus a "Duplicate webhook ignored" ledger entry (`WEBHOOK_DUPLICATE`) and changes
nothing else.

To see a forged delivery refused, change one byte of the body, keep the old signature
**and use a new event id** (say `evt_local_2`): you get `400`. With the old id you would
still get `200`, because an event id that was already processed is acknowledged before
the signature is looked at. A refused delivery leaves only an `unverified` note and does
not spoil the id: when the genuine delivery with that id arrives, it is processed
normally.

(An event with no order is recorded and ignored — the point of this check is the
signature and idempotency behaviour, not a payment.) The automated tests do this with
real HMAC signatures for every case in [Testing](#testing).

### 4.5 Production requirements

- A public **HTTPS** URL on your real API host, in the Dashboard's **Live Mode** (set the
  webhook up there too, with the **live** webhook secret — the documentation pages
  consulted do not say whether a Test Mode webhook carries over, so check the Live
  Mode Webhooks page rather than assume).
- The same webhook secret in the Dashboard and in *Payment Settings*.
- `DJANGO_ALLOWED_HOSTS` containing the API host, `NUM_PROXIES` matching your proxy
  layers, `REDIS_URL` set.
- Nothing slow in front of the endpoint: a 2xx must come back within 5 seconds.
- A person reads the alert email, and *Webhook events* is watched for rows with an
  error. A webhook that was disabled after 24 hours of failures does not re-enable
  itself.
- `reconcile_payments` on a schedule ([section 8](#8-reconciliation-and-manual-review)):
  it is the safety net for a webhook that never arrived.

---

## 5. The payment lifecycle

### 5.1 Payment statuses

A payment has one of these statuses, and `apps/payments/lifecycle.py` holds the one list
of moves between them. Every status change is checked against that list, and a move that
is not on it is refused before anything is written.

| From | Can move to |
|---|---|
| `CREATED` | `ORDER_CREATED`, `CANCELLED` |
| `ORDER_CREATED` | `PENDING`, `AUTHORIZED`, `CAPTURED`, `FAILED`, `CANCELLED`, `EXPIRED`, `VERIFICATION_FAILED` |
| `PENDING` | `AUTHORIZED`, `CAPTURED`, `FAILED`, `CANCELLED`, `EXPIRED`, `VERIFICATION_FAILED` |
| `AUTHORIZED` | `CAPTURED`, `FAILED`, `REFUNDED` |
| `CAPTURED` | `PARTIALLY_REFUNDED`, `REFUNDED` |
| `FAILED`, `VERIFICATION_FAILED`, `CANCELLED`, `EXPIRED` | `ORDER_CREATED` (a retry), and still `PENDING`, `AUTHORIZED`, `CAPTURED` |
| `PARTIALLY_REFUNDED` | `REFUNDED` |
| `REFUNDED` | nothing — the only final status |

Two rules worth knowing:

- **"Failed" describes an attempt, not the order.** Razorpay Checkout lets a customer
  retry inside the same modal (a declined card, then UPI) and the retry can succeed on the
  same order. A transient verification error says nothing about whether money moved.
  So `FAILED`, `VERIFICATION_FAILED`, `CANCELLED` and `EXPIRED` can still move forward
  to pending, authorized or captured when verified evidence arrives — refusing it would
  leave a customer who genuinely paid showing as unpaid.
- **Only one order is live per payment.** A new order can be started only from `CREATED`,
  `FAILED`, `VERIFICATION_FAILED`, `CANCELLED` or `EXPIRED`; a payment in flight must
  resolve first, and asking for an order while one is live returns that same order (so a
  double click or a page refresh never makes a second one). A partial unique database
  constraint backs this up, so two requests racing cannot create two active orders.
  Starting a retry retires the earlier orders, but a retired order can still be paid from
  a checkout window the customer left open: verification and the webhook find orders by
  Razorpay's id whatever their status, and a second capture against an already-paid phase
  is flagged for review as a possible double charge. History is never deleted.

### 5.2 What the customer is shown

The backend decides which of nine states a phase is in (`lifecycle.display_state`);
the browser never maps a raw status to a label.

| Display state | Backend situation | What the customer can do |
|---|---|---|
| **Not due** | No payment yet, and the project is not at a point where the phase can be paid | Nothing yet |
| **Due** | No payment yet but payable, or an order exists and nothing has been paid | **Pay Now** |
| **Processing** | `PENDING`: the customer has paid or is paying; confirmation is outstanding | Wait; **Check Status** |
| **Verification pending** | `AUTHORIZED`: Razorpay holds the payment and is about to capture it | Wait; **Check Status** |
| **Paid** | `CAPTURED` or `PARTIALLY_REFUNDED` — verified by the backend | Nothing; no pay button |
| **Failed** | `FAILED` or `VERIFICATION_FAILED` | **Try Again** |
| **Cancelled** | `CANCELLED` or `EXPIRED` | **Try Again** |
| **Reconciliation required** | Any unsettled payment the books and Razorpay disagree about (`needs_review`) | Contact support; no new order |
| **Refunded** | `REFUNDED` | Contact support |

Money that was received always shows **Paid**, even when the payment is flagged for review:
a flag does not un-pay a customer. The customer screens also never offer a button the
backend would refuse: whether a phase can be paid, and if not why, comes from the
backend (`advance_can_pay` / `final_can_pay` and the `*_blocked_reason` strings).

The project's one-line payment position is one of **Advance pending**, **Advance paid**,
**Final payment pending** or **Fully paid**. The assigned developer sees only that line,
whether each phase is paid, and whether work may begin — no amounts, no payment ids, no
failure reasons and no review state.

### 5.3 Three channels, one state machine

| Channel | Trigger | Specific checks before it hands over |
|---|---|---|
| **Checkout verification** (`…/verify/`) | The browser sends the three strings Razorpay Checkout returned | The booking is the customer's own and the order id is one of that phase's orders (otherwise a 404); the signature — HMAC-SHA256 of `order_id\|payment_id` under the key secret — verifies; then Razorpay's API is asked for the payment itself: its order, amount and currency must equal the order's, and its status must be authorized or captured |
| **Webhook** (`/webhook/`) | Razorpay calls the endpoint | Signature over the raw body; event id not seen before; the payment's order is one of ours |
| **Refresh** (`…/refresh/`) | The customer presses *Check Status*, or the page's bounded poll fires | Asks Razorpay directly; "unavailable" is reported honestly and changes nothing |

Each hands a validated observation to `PaymentSettlementService` (`record_payment`,
`record_failure`, `record_pending`), which takes the row locks (payment first, then
order — everywhere, in that order, so concurrent callers cannot deadlock), re-reads the
payment, and applies it. It then calls `PaymentFinalizationService`, which works out what the
payment means for the project (sections [5.4](#54-after-the-advance) and
[5.5](#55-completion)).

What is checked before money is recorded: the Razorpay payment belongs to **this**
order; its amount equals the order's amount exactly; its currency equals the order's.
Only a **captured** payment is recorded as paid. One that is only authorized is recorded
as "Verification pending" until Razorpay captures it, and one Razorpay still reports as
created is "Processing". An amount or currency that differs, or a Razorpay payment that
is already recorded against a different order, is **not** recorded as paid — it is
flagged for review ([section 8](#8-reconciliation-and-manual-review)).

### 5.4 After the advance

Once the advance is verified the project is **eligible to start work**. The payment
code does not move the project itself: it reports eligibility, and the existing Part 5
project state machine (`ProjectLifecycleService.start_project`) is what lets work
begin. The final payment becomes payable only when the project is ready for delivery or
delivered **and** the advance is verified.

### 5.5 Completion

A project is completed **only** by verified backend state, never by a browser's
"success" and never by checkout closing. `ProjectCompletionService.complete_if_ready`
completes a project when **all** of these hold:

- its status is `delivered` (the only state the existing machine completes from);
- a delivery is on record;
- the agreed price is fully accounted for by verified, settled payments;
- no payment of the project is waiting for manual review.

It goes through the existing state machine (`BookingService.transition_status`), writes
the timeline events (*Delivery accepted*, *Project completed*) and notifies the customer
and the developer (the developer's message has no amounts). It runs inside a row lock
and re-reads the status, so two callers racing — a duplicate webhook, the delivery hook,
an admin closing a review that was holding the project, the scheduled sweep — produce
**exactly one** completion.

Worth knowing:

- **Paying the balance on a delivered project counts as accepting the delivery.** The
  delivery's `accepted_at` is set when the final payment completes the project.
- **Paying ahead of delivery** is allowed once the project is ready for delivery; the
  project then completes by itself the moment it is delivered. (That delivery hook runs
  only while the **Payments** feature flag is on. With the flag off, the customer's own
  acceptance of the delivery — or the `reconcile_payments` sweep — completes it.)
- **A failed or pending final payment never completes a project**, and a completed
  project can never be paid again — the backend refuses it whatever the payment rows say.
- If a crash leaves a delivered, fully paid project not completed, `reconcile_payments`
  finishes it (it needs no gateway).

---

## 6. The 50/50 calculation

One implementation, used everywhere: `PaymentCalculationService` in
`apps/payments/services.py`, on top of `apps/payments/money.py`. Nothing else computes
a share, and nothing uses floating point.

- **The split.** `advance = round(total × 50 / 100)`, rounded half-up to two decimals;
  `final = total − advance`. Deriving the final by subtraction rather than rounding both
  halves is what guarantees the two always add to the total (₹999.99 splits into ₹500.00
  and ₹499.99).
- **The snapshot.** The first time an order is requested the project's terms are copied
  into an immutable `ProjectPriceSnapshot`: package name, agreed price, currency, the
  split percentage, advance and final amounts. A later change to the catalogue price,
  the package or the configured currency never moves a project's amounts. It cannot be
  edited or deleted (the model refuses, and database constraints require a positive
  price, amounts that add up, and a split between 1 and 99%).
- **The advance order** is for the snapshot's advance amount.
- **The final order** is for **the agreed price minus everything already verified as
  paid** — computed by the backend at the moment the order is created, never below
  zero, and never a duplicate: once the final is settled there is nothing left to
  order.
- **Smallest unit.** Razorpay's Create Order API takes the amount "in the smallest
  currency sub-unit" (paise for INR: ₹299 is `29900`); `to_paise` does that one
  conversion. Razorpay's documentation gives a minimum order of 100 of that unit (INR
  1.00), so both halves of a split must be at least 1.00 in the currency; a price that
  cannot be split into two payable halves is refused before any order is made, with a
  clear message.
- **Over- and underpayment.** Only what Razorpay verifiably captured counts toward
  `amount_paid`. A payment whose amount or currency differs from its order — more *or*
  less — is recorded as `AMOUNT_MISMATCH` (or `CURRENCY_MISMATCH`), is **not** settled,
  and is flagged for manual review. A second capture against a phase that is already
  paid (two checkout windows both completed, say) is kept as its own transaction, flagged
  as a possible double charge, and reported as `overpaid_amount`. The flag holds the
  project from completing; the app does not hide the extra money, absorb it, or refund it
  by itself.

---

## 7. Security rules

1. **No secret reaches the frontend.** The key secret and webhook secret live encrypted
   in `PaymentConfiguration`; the settings API takes them as write-only fields.
2. **No secret in any API response.** Response serializers expose none; only the public
   Key ID is returned.
3. **No secret in any log.** Nothing the payment code logs includes a key, a secret, a
   signature or request data — the tests read the captured log output after the whole
   workflow, failures included. What a customer is shown about a failure is Razorpay's
   own customer-facing error text or one of the app's fixed sentences; technical detail
   (an exception's type and message, truncated) goes only to the admin-only ledger.
4. **No customer sees another customer's payment.** Every payment endpoint is scoped to
   the booking's customer; another customer's payment is a 404, not a 403.
5. **No developer changes a payment.** Developers have read-only access to a status with
   no amounts, and no payment endpoint accepts a developer's write.
6. **No frontend amount is ever used.** The order endpoints take no amount at all; the
   verify endpoint reads exactly three strings and ignores anything else in the body.
7. **No client status overrides the backend.** Nothing in a request is read as a status
   or a "success" flag. The one thing a browser asserts — the checkout result — is
   proven by a signature and by asking Razorpay, never believed.
8. **No duplicate webhook duplicates a transaction.** Idempotency on the event id, a row
   lock, and unique constraints on the Razorpay payment id.
9. **No duplicate payment completes a project twice.** One locked, re-read completion
   path; a completed project refuses further payments.

Also: the webhook is `csrf_exempt` and has no login because the signature is its
authentication, and nothing else is; order creation and verification are rate-limited per
user (`payment_action`, 20/min); the status refresh has its own limit (`payment_refresh`,
20/min); the webhook is rate-limited per address (`payment_webhook`, 300/min); payment
history is append-only (the payment-event and price-snapshot models refuse updates and
deletes; the foreign keys from payments to bookings, customers, orders, transactions and
refunds are `PROTECT`, so deleting a booking or a user cannot take payment history with
it; and the Django admin for every payment model is read-only — all enforced by the
application, not by database triggers); and the only external script the payment screens
load is Razorpay's checkout script. The frontend has source-level tests that fail if
payment code starts parsing or doing arithmetic on money, inventing a "paid" from a raw
status, writing to storage or the console, or contacting another host.

One thing to handle with care: the verified body of each webhook is kept on its
`WebhookEvent` row exactly as Razorpay sent it, for debugging. It is visible only in the
Django admin, never through the API, but Razorpay's payment entity can include details
about the payer, so treat access to the database and the admin accordingly.

---

## 8. Reconciliation and manual review

Money can go out of step with Razorpay: a customer paid but the browser lost the
connection and the webhook never arrived, or the amounts differ. The foundation here
**flags, never hides, and never silently fixes.**

- **What gets flagged.** A payment whose state disagrees with Razorpay, or an amount or
  currency mismatch, is marked `needs_review` and gets a ledger entry. A payment under
  review blocks new orders for that phase and blocks the project completing.
  Findings are one of: `internal_paid_razorpay_differs`, `razorpay_captured_internal_pending`,
  `amount_mismatch`, `currency_mismatch`, `missing_internal_transaction`,
  `duplicate_transaction`.
- **Admin screen.** *Payments* (`/admin/payments`, in the admin sidebar's *Payments*
  group) lists every payment, with a **Needs review** badge on flagged ones and filter
  chips for phase (Advance, Final) and outcome (Successful, Failed, Pending, Verification
  failed, Reconciliation required, Refunded). It shows a reconciliation overview — how
  many payments are waiting for a person, split by whether money was received and by
  phase, how many failed verification, when a check last ran, and the latest findings —
  and each payment's details offer **Check with Razorpay** (compares that payment with
  Razorpay now) and **Mark reviewed** (requires a written note, recorded with the
  admin's identity; if the review was holding back a delivered, fully paid project, the
  project completes). Nothing on that screen edits an amount or a status.
- **Scheduled check.** Run it from a scheduler (cron, your platform's scheduled job),
  for example every 15 minutes:

  ```bash
  python manage.py reconcile_payments
  # options and their defaults:
  #   --older-than-minutes 30   only payments untouched this long (a customer mid-checkout is not a mismatch)
  #   --newer-than-days 7       ignore older payments
  #   --limit 100               most payments to check per run
  ```

  It checks in-flight payments (and ones recorded as failed that Razorpay may since
  have completed), only **records** disagreements, skips payments already under review,
  logs one ledger entry per run (the admin screen's "last checked"), and first completes
  any delivered, fully paid project a crash left waiting. If the gateway is switched off
  or unconfigured it stops with an error.

---

## 9. API reference

All under `/api/payments/`. Paths take the booking's UUID.

| Method and path | Who | Notes |
|---|---|---|
| `POST bookings/<id>/advance/order/` | The booking's customer | Creates the advance order — or returns the live one if there is one. Takes no body. Rate limit `payment_action`. |
| `POST bookings/<id>/advance/verify/` | The booking's customer | Body: `razorpay_order_id`, `razorpay_payment_id`, `razorpay_signature`. Rate limit `payment_action`. |
| `GET bookings/<id>/advance/status/` | Customer, admin (full); assigned developer (narrow, no amounts) | The phase's payment, or `null` |
| `POST bookings/<id>/final/order/`, `…/final/verify/`, `GET …/final/status/` | As above | The same three for the final phase |
| `GET bookings/<id>/summary/` | Customer, admin (full); assigned developer (no amounts) | Totals, amounts paid and due, display states, `*_can_pay` and reasons, project payment status, `work_eligible`, `needs_review` |
| `POST bookings/<id>/refresh/` | The booking's customer | Asks Razorpay and settles what it finds. Takes no body. Returns `{result: {status, refreshed}, summary}`, `status` being `updated`, `unchanged`, `nothing_to_check` or `unavailable`. Rate limit `payment_refresh`. |
| `GET history/`, `GET history/<id>/` | Customers (their own payments only) | Paginated (20 a page) payment history, and one payment's detail: attempts, refunds and events, safe fields only |
| `GET admin/reconciliation/` | Admin | The overview counts |
| `GET admin/payments/` | Admin | Filters: `phase=ADVANCE_PAYMENT\|FINAL_PAYMENT`, `outcome=successful\|failed\|pending\|verification_failed\|reconciliation_required`, `status`, `needs_review`, paging |
| `GET admin/payments/<id>/` | Admin | Full detail with the event ledger |
| `POST admin/payments/<id>/reconcile/` | Admin | Checks one payment against Razorpay. Rate limit `payment_action`. |
| `POST admin/payments/<id>/resolve-review/` | Admin | Body: `note` (required, up to 500 characters) |
| `POST webhook/` | Razorpay (signature) | [Section 4](#4-webhooks) |

Frontend routes: `/bookings/<id>/payment` (the two phases and the summary — for the
booking's customer; an admin can look but not pay), `/dashboard/payments` (the
customer's payment dashboard), `/dashboard/payments/<paymentId>` (one payment),
`/admin/payments` and `/admin/payment-settings`. The developer's payment view is a
status panel on the project page, with no amounts.

---

## 10. The payment-event ledger

`PaymentEvent` is append-only and never holds a secret or a full webhook body. Every
moment in a payment's life writes one. The stored names, and how they map onto the moments
the product specification lists:

| Moment | Stored as |
|---|---|
| Order created | `ORDER_CREATED` |
| Payment attempted | `PAYMENT_ATTEMPTED` — written the first time a Razorpay payment is seen against an order, by whichever channel saw it first (a checkout verification request itself logs `VERIFICATION_ATTEMPTED`) |
| Authorized | `PAYMENT_AUTHORIZED` |
| Captured | `CAPTURED` |
| Failed | `FAILED` |
| Signature verified / failed | `SIGNATURE_VERIFIED` / `SIGNATURE_FAILED` (and `VERIFIED` / `VERIFICATION_FAILED` for the outcome of a checkout verification as a whole) |
| Webhook received / duplicate / unverifiable | `WEBHOOK_RECEIVED` / `WEBHOOK_DUPLICATE` / `WEBHOOK_VERIFICATION_FAILED` |
| Amount / currency mismatch | `AMOUNT_MISMATCH` / `CURRENCY_MISMATCH` |
| Reconciliation required | `RECONCILIATION_MISMATCH` (plus `Payment.needs_review`) |
| Reconciliation clean / review resolved | `RECONCILIATION_OK` / `REVIEW_RESOLVED` |
| Final payment became eligible | `FINAL_PAYMENT_ELIGIBLE` |
| All payments of the project completed | `PROJECT_PAYMENT_COMPLETED` |
| Refunds | `REFUND_INITIATED` / `REFUND_PROCESSED` / `REFUND_FAILED` |

The older names stay as they were: renaming a stored value would rewrite history.

---

## 11. Going live

Razorpay's own go-live notes, then this app's:

1. **Live keys.** Razorpay requires the website details where you will collect payments
   before it will generate Live Mode keys, and says it verifies the website within 3
   working days. Test keys only process simulated transactions, so until Live keys are in
   *Payment Settings* the app is not taking real money. (The settings form refuses a
   `rzp_test_` key in Live mode and a `rzp_live_` key in Sandbox mode.)
2. In *Payment Settings*: the live Key ID (`rzp_live_…`), Mode **Live**, the live key
   secret, the live webhook secret; **Test Connection**; leave the gateway enabled.
3. **Webhook** in the Dashboard's Live Mode ([section 4.5](#45-production-requirements)).
4. **Capture.** Razorpay captures payments automatically by default, and says authorized
   payments must be captured within 3 days or they are refunded automatically. This app
   never calls Razorpay's capture API, so keep **automatic capture on** in the Dashboard
   (*Account & Settings → Capture and refund settings*, under *Payments and refunds*).
5. **Keys are secrets.** Never commit them, never paste them in a ticket or chat. Razorpay's
   guidance: do not share the key secret with anyone or on any public platform. If one is
   exposed, regenerate it in the Dashboard (the old key can be deactivated immediately or
   within 24 hours), update *Payment Settings*, and check recent payments for anything
   unexpected.
6. `CONFIGURATION_ENCRYPTION_KEY`, `DJANGO_ALLOWED_HOSTS`, `NUM_PROXIES`, `REDIS_URL` set
   ([section 3](#3-environment-variables)).
7. `reconcile_payments` scheduled; the webhook alert address monitored.
8. Make one small real payment end to end before announcing it.

---

## 12. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| The webhook shows failures in the Dashboard; the response is `400` | The webhook secret in *Payment Settings* does not match the one in the Dashboard, or none is saved. Re-enter the same string in both. Check *Webhook events* for `Webhook signature verification failed.` |
| `Invalid HTTP_HOST header` in the backend log | A tunnel host is not allowed in development. Add exactly the host the message names to `DJANGO_DEV_EXTRA_ALLOWED_HOSTS` and restart. |
| The Dashboard refuses the webhook URL | `localhost` and some tunnelling domains are blocked by Razorpay. Use a different tunnel hostname. |
| The webhook was disabled in the Dashboard | Deliveries failed for 24 hours. Fix the cause, then re-enable it in the Dashboard. Run `reconcile_payments` to catch up on anything missed. |
| A paid test payment still shows *Processing* or *Verification pending* | The webhook has not arrived. Press **Check Status**, or run `python manage.py reconcile_payments --older-than-minutes 0`. If Razorpay shows the payment only as *authorized*, check capture is automatic. |
| *Check Status* says "We couldn't reach our payment provider just now, so nothing was updated" | Razorpay could not be reached; nothing was changed. Try again in a moment. |
| **Pay Now** is missing and a reason is shown | The gateway is off, the project is not at a payable point, an order is already in flight, or the payment is under review. The reason text comes from the backend. |
| "Reconciliation required" | The amount or currency differed from the order, or the books and Razorpay disagree. An admin reviews it on *Payments* and resolves it with a note. |
| Stored Razorpay secrets stopped working after a deploy | `CONFIGURATION_ENCRYPTION_KEY` (or, if unset, `DJANGO_SECRET_KEY`) changed. Re-enter the secrets in *Payment Settings*. |

---

## 13. What this deliberately does not do

This part stops at verification, the 50/50 workflow and financial state. It does not
include: developer withdrawals or a wallet, commission settlement, automated refunds
(refund *records* and webhook handling exist; starting a refund is a person's decision
in the Razorpay Dashboard), internal chat, WhatsApp, a blog CMS, customer support
tooling, reviews, or paid rebooking for bug fixes.

---

## Testing

The payment tests run in the normal backend and frontend suites (CI runs both):

```bash
cd backend && python manage.py test apps.payments --settings=config.settings.test
cd frontend && npm test
```

Backend: the `apps/payments/tests/test_part7_*.py` files cover the calculation, the
snapshot, the workflow, the three channels' convergence, the status refresh,
reconciliation, the API, security (including that no secret appears in a response or a
log), concurrency and migrations. The test settings use in-memory SQLite, which
serialises writers, so a race that PostgreSQL would allow cannot happen there: the
concurrency tests check `connection.vendor` and expect different outcomes on each engine,
and they only demonstrate the row locks on PostgreSQL. Before a release, run the payments
suite against a throwaway PostgreSQL server with a small settings file of your own that is
not committed — for example `backend/config/settings/test_postgres_local.py`:

```python
from .test import *  # noqa: F401,F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "craftlaunch_test",
        "USER": "<a role that may create databases>",
        "PASSWORD": "<its password>",
        "HOST": "127.0.0.1",
        "PORT": "5432",
    }
}
```

```bash
cd backend && python manage.py test apps.payments --settings=config.settings.test_postgres_local
```

Django creates and drops its own `test_…` database, so the role needs permission to create
databases. Frontend: the payment components, pages and API client are tested with Vitest
and Testing Library, including double-click and refresh behaviour, pending and failed
states, and that a completed project has no active pay button.

---

## Sources

Razorpay documentation consulted for this guide (the `.md` addresses are Razorpay's
plain-text renderings of the same pages):

- [Webhooks — best practices](https://razorpay.com/docs/webhooks/best-practices.md)
- [Webhooks — FAQs](https://razorpay.com/docs/webhooks/faqs.md)
- [Webhooks — validate and test](https://razorpay.com/docs/webhooks/validate-test.md)
- [Webhooks — set up and edit](https://razorpay.com/docs/webhooks/setup-edit-payments.md)
- [Webhooks — events](https://razorpay.com/docs/webhooks/all.md)
- [Standard Checkout — integration steps](https://razorpay.com/docs/payments/payment-gateway/web-integration/standard/integration-steps.md)
- [Orders API — create an order](https://razorpay.com/docs/api/orders/create.md)
- [Capture and refund settings](https://razorpay.com/docs/payments/dashboard/account-settings/capture-refund.md)
- [API keys](https://razorpay.com/docs/payments/dashboard/account-settings/api-keys.md)
- [Test card and payment details for Test Mode](https://razorpay.com/docs/payments/payments/test-card-details/)
