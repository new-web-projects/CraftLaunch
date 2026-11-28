# Architecture — Part 1: Project Foundation

## Settings structure

`backend/config/settings/` is split into four modules instead of one
`settings.py`:

| Module          | Used for                                    | Database                       | `DEBUG` |
| --------------- | -------------------------------------------- | ------------------------------- | ------- |
| `base.py`       | Everything environment-agnostic (installed apps, middleware, templates, DRF defaults) | — | — |
| `development.py`| Local dev (`manage.py`'s default)            | Neon, via `DATABASE_URL`        | `True`  |
| `production.py` | Deployed environments                        | Neon, via `DATABASE_URL`        | `False` |
| `test.py`       | `manage.py test` and CI                      | In-memory SQLite                | `False` |

`base.py` never defines `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS` or
`DATABASES` — each environment module supplies those explicitly. This
is deliberate: a missing environment variable should crash the
environment that needed it at startup, not silently inherit a base
default that happens to be wrong for that environment (e.g. `DEBUG`
defaulting to `True` because `production.py` forgot to override it).

`test.py` wasn't in the original task list — it's here because
"Build Verification" needs to mean something repeatable. Unit tests
run against in-memory SQLite for speed and zero setup (no Neon
credentials needed to run `manage.py test` locally), while CI
(`.github/workflows/ci.yml`) additionally runs `manage.py check --deploy`
against `production.py` with a real Postgres service container, so
engine-specific and settings-specific issues still get caught before
merge.

## Why no local Postgres container

The spec commits to Neon specifically, in every environment — not
"Postgres in prod, SQLite in dev." `docker-compose.yml` and
`docker-compose.prod.yml` both point `DATABASE_URL` at Neon rather than
running a `db:` service, and local development is expected to use a
[Neon branch](https://neon.tech/docs/introduction/branching) of the
same project rather than a locally-run database engine. This keeps dev
and prod on identical database behavior. (`test.py` is the one
exception, and only for the fast unit-test path — see above.)

## Environment variables: documented now, consumed later

Both `.env.example` files list variables in two groups: **Active in
Part 1** and **Reserved for later parts (not read by any code yet)**.
The full surface area (`STORAGE_PROVIDER`, `AWS_*`, `CLOUDINARY_*`,
`RAZORPAY_*`, JWT lifetimes) is written down now so the environment
contract is visible from day one, without wiring up the Django settings
or view logic that would actually use them — that logic belongs to the
part that implements each feature.

## The path to Admin-editable settings

The product spec requires site name, logo, support email, storage
provider, payment settings and theme to be editable from the Admin
Panel — never hardcoded. That requires a `Settings` model and an Admin
API, both explicitly out of scope for Part 1 (no database models yet).
What Part 1 does instead is shape the code so that switch-over is a
small, contained change later:

- `frontend/src/config/site.ts` exports `siteConfigFallback` and a
  `getSiteConfig()` function. Right now `getSiteConfig()` just returns
  the fallback; once the Settings API exists, only this function
  needs to change to fetch from it, with the fallback kept as a
  last-resort default if that request fails.
- `shared/constants/roles.py` documents the `Role` choices a future
  `apps/accounts` app's `User` model should use.
- Nothing in Part 1 hardcodes the site name, logo URL, or support
  email anywhere else — they all route through `siteConfigFallback`.

## Deployment topology

```
                        ┌────────────────────┐
  Browser  ───────────▶ │   nginx (80/443)   │
                        └─────────┬──────────┘
                     ┌────────────┼─────────────┐
                     ▼                          ▼
           /  (everything else)         /api/, /admin/, /static/, /media/
                     │                          │
                     ▼                          ▼
        ┌─────────────────────┐      ┌───────────────────────┐
        │ frontend (Next.js)  │      │ backend (Django+DRF)  │
        │ standalone server,  │      │ gunicorn, 3 workers    │
        │ port 3000           │      │ port 8000              │
        └─────────────────────┘      └───────────┬────────────┘
                                                   │
                                                   ▼
                                        Neon Postgres (managed,
                                        external to this compose file)
```

`deployment/docker/frontend.Dockerfile` and `backend.Dockerfile` are
the production images nginx sits in front of;
`frontend.dev.Dockerfile` / `backend.dev.Dockerfile` are lighter images
used only by `docker-compose.yml` for local hot-reload and are never
deployed.

## Known items carried forward on purpose (Part 1)

- ~~**DRF permissions are wide open (`AllowAny`) globally.**~~
  **Resolved in Part 2:** `DEFAULT_PERMISSION_CLASSES` is now
  `IsAuthenticated`; individual views opt into `AllowAny` explicitly
  (register, login, refresh, forgot/reset-password, verify-email).
- ~~**A moderate npm audit advisory (PostCSS XSS) ships transitively
  inside `next`'s own dependency tree.**~~ **Resolved in Part 2** by
  upgrading to Next.js 16.2.11 — see the Part 2 npm audit notes below
  for what that upgrade actually fixed vs. what's still open.
- **shadcn/ui's CLI (`npx shadcn add ...`) was not run against the live
  registry during development** — the sandbox this was built in
  couldn't reach `ui.shadcn.com`. `components.json`, `src/lib/utils.ts`
  and the CSS theme tokens in `globals.css` were hand-authored to match
  what the CLI would generate, so `npx shadcn add button` (etc.) should
  work normally on a machine with normal internet access. Still true
  in Part 2 — all of this part's UI primitives (Input, Label, Card,
  Alert, Separator) were hand-authored the same way.

---

# Part 2: Authentication & Authorization

## JWT + cookie design

- **Access token:** returned in the login/refresh response body, kept
  in memory only (`frontend/src/lib/api-client.ts`) — never
  localStorage/sessionStorage. Lost on a full page reload by design.
- **Refresh token:** set as an httpOnly, Secure (in prod), SameSite=Lax
  cookie, scoped to `/api/auth/`. Never appears in any JSON response.
  Rotated on every use (`ROTATE_REFRESH_TOKENS` + `BLACKLIST_AFTER_ROTATION`).
- **Session-hint cookie:** a third, non-httpOnly cookie holding just
  `"1"` — nothing sensitive. Lets `src/proxy.ts` (Next.js 16's
  replacement for `middleware.ts`) and `AuthProvider` make a fast,
  non-authoritative "is it worth trying a silent refresh" decision
  without ever touching the real token. The proxy's redirect is
  explicitly documented as a UX shortcut, not a security boundary —
  the Django API enforces the real authorization on every request
  regardless of what the proxy decides.
- **"Remember me"** is enforced twice: a longer JWT lifetime
  (`JWT_REMEMBER_ME_LIFETIME_DAYS`) and, independently, the cookies
  themselves get a real `max-age` only when remembering — otherwise
  they're browser session cookies with no `max-age` at all, so they
  disappear when the browser closes even before the (shorter) token
  expiry would have kicked in.
- **Why access tokens stay short-lived:** blacklisting a refresh token
  (logout, logout-all, revoke-session) does *not* retroactively
  invalidate an access token already issued from it — that's inherent
  to how JWTs work, not a bug. `ACCESS_TOKEN_LIFETIME` defaults to 15
  minutes specifically to bound that window.

## Role isolation

Three roles (`ADMIN` / `DEVELOPER` / `CUSTOMER`) share one `User`
table (role field) but get three *separate* profile tables
(`CustomerProfile` / `DeveloperProfile` / `AdminProfile`, from a shared
abstract `BaseProfile`) rather than one shared table with a role
column — see the models.py docstring. `apps/accounts/permissions.py`
adds `IsCustomer` / `IsDeveloper` / `IsAdminRole` / `IsSuperAdmin` for
future role-gated endpoints; `IsSuperAdmin` checks Django's own
`is_superuser`, not the `role` field, since only a true Super Admin
(bootstrapped via `createsuperuser`) can create further Admins.

## Redis is now required infrastructure

Rate limiting (login throttle, password-reset throttle) and account
lockout both depend on a cache shared across all of gunicorn's worker
processes — `LocMemCache` is per-process, which would silently make a
"5/min" limit actually allow 5×workers/min in production. Both
compose files and CI now include Redis; the same Neon reasoning above
applies here too (see `docker-compose.prod.yml`'s comment: production
should point `REDIS_URL` at a managed Redis, not a bare container).

## Bugs caught by actually running this

- A missing `apps/accounts/__init__.py` silently turned the app into a
  namespace package, which broke `manage.py test`'s dotted test-label
  discovery with a confusing `NoneType` error.
- Token rotation was blacklisting the *old* refresh token after
  mutating its own jti into the new token's jti — since `blacklist()`
  reads whatever jti is currently on the object, this would have
  blacklisted the new token's jti instead of the old one, leaving the
  original refresh token silently still valid. Fixed by blacklisting
  before mutating (see `accounts/views.py` `RefreshView`).
- `remember_me` was computed at login but never stored as a token
  claim, so it silently reset to `False` on the very first refresh.
  Fixed in `accounts/jwt.py`.
- DRF's `SimpleRateThrottle.THROTTLE_RATES` is snapshotted onto the
  throttle class at import time — `override_settings` on
  `REST_FRAMEWORK` does *not* retroactively change it for an
  already-imported throttle class, even though Django's
  `setting_changed` signal makes it look like it should. The dedicated
  throttle test (`tests/test_throttling.py`) patches the class's rate
  dict directly instead.

## npm audit: two real fixes, one accepted/tracked issue

- Adding new dependencies surfaced 3 *genuine* high-severity CVEs in
  Next.js itself (not the false-positive-downgrade pattern from Part
  1) — fixed by upgrading to the just-released 16.2.11 patch.
- That still left `sharp` (Next's optional image-optimization
  dependency) on a vulnerable version, because Next.js's own declared
  range doesn't reach the patched release yet. Fixed with a
  `package.json` "overrides" entry forcing the patched version
  directly, verified the build still succeeds with it.
- **Still open, accepted:** `eslint-config-next`'s bundled
  `eslint-plugin-react`/`eslint-plugin-import`/`eslint-plugin-jsx-a11y`
  depend on a vulnerable `minimatch`/`brace-expansion` (DoS via
  unbounded glob expansion). This is a dev-tooling-only dependency —
  it never ships to the browser or the production server — so the
  real-world exposure is low. Bumping `eslint` to 10.x satisfies the
  declared peer range but was tested and found to genuinely crash
  `eslint-plugin-react` at runtime (`getFilename is not a function`),
  so it was reverted rather than shipped broken. Tracked for whenever
  `eslint-config-next` updates its own bundled plugin versions, not
  force-fixed now — same judgment call as the postcss issue in Part 1,
  for the same reason: a real, tested incompatibility beats a cleaner
  audit report.

---

# Part 3: Core Database Architecture & Booking Foundation

## Three apps, one dependency direction

`apps/core` (shared abstract mixins, no models of its own) →
`apps/catalog` (what's for sale) → `apps/bookings` (orders against the
catalog). Bookings imports catalog; catalog never imports bookings.
Clean Architecture's dependency rule in practice: the thing being sold
doesn't know orders exist.

## Three category axes, on purpose

`ServiceCategory` (what kind of *work* — New Website, Redesign, Bug
Fix, Maintenance), `WebsiteCategory` (what *industry* the result is
for — E-commerce, Portfolio, Blog), and `WebsiteType` (what
*structure* — Landing Page, Web App) are three independent models
rather than one merged "category" concept, because a Package belongs
to exactly one ServiceCategory (pricing tiers differ by kind of work)
while a Booking picks a WebsiteCategory and WebsiteType independently
of which service was purchased.

## ProjectStatus is a table, not an enum

`Booking.status` is a ForeignKey to `ProjectStatus`, not a
`TextChoices` field — matching Part 1's "everything admin-editable"
goal. Adding or reordering a workflow status later is a data change
(edit a row), not a code change. Seeded via
`bookings/migrations/0002_seed_project_status.py` with the exact 9
statuses the spec lists, a single admin-configurable default, and a
DB-level constraint (`unique_default_status`) ensuring exactly one row
can be the default at a time.

## UUID vs. integer primary keys

UUIDs where a row is private and gets referenced directly in a URL
(`Booking`, `ProjectAttachment`) — non-guessable, no enumeration risk.
Plain integers on the public catalog side (`Package` and every lookup
table) — anyone can already browse the full package list, so an
incrementing id leaks nothing an attacker couldn't already see, and
it's simpler in the Django admin. "Leaf" sub-entities that are always
accessed via their parent booking rather than directly by URL
(`CustomerRequirement`, `BookingNote`, `BookingTimeline`,
`DeveloperAssignment`) also stay integer PKs for the same reason.

## Soft delete and the "repository" question

`SoftDeleteModel` (apps/core/models.py) gives every model that needs
it an `objects` manager that transparently excludes deleted rows and
an `all_objects` manager that doesn't, for admin/reporting use. This
project uses Django's own Manager/QuerySet as the repository/data-
access layer (`PackageManager.published()`, `BookingManager.for_user()`)
rather than a separate parallel repository class per model — the ORM
already *is* that abstraction; a second layer wrapping
`Package.objects.filter(...)` calls would mostly just rename methods.
Services (`BookingService`, `PackageService`, `AttachmentService`) sit
above the managers and own the actual business logic — booking
creation, status transitions, publish/hide, file upload — so the same
rules apply whether they're triggered from the API, a future admin
action, or a management command.

## Storage abstraction

`apps/bookings/storage.py` defines a `StorageBackend` protocol with
three implementations (`LocalStorageBackend`, `S3StorageBackend`,
`CloudinaryStorageBackend`) and `get_storage_backend(provider=None)`.

Which provider is *active* is an admin setting, not an environment
variable: `StorageConfiguration.active_provider` (Admin → Storage
Settings, with its credentials) decides where new uploads go, so it can
be switched without a deployment. `STORAGE_PROVIDER` and the `AWS_*` /
`CLOUDINARY_*` variables only seed that row the first time the database
is migrated (`apps/configuration/migrations/0002_seed_from_env.py`), and
are the fallback if the configuration table can't be read.

Every stored file records where it was actually saved
(`storage_provider` and `storage_key` on `ProjectAttachment`; a
delivery's files are attachments too). Anything touching an *existing* file —
deleting it, producing a download link — calls
`get_storage_backend(that_file.storage_provider)`, so a file uploaded
before an admin switches providers is still found where it lives.
Downloads always go through an authenticated endpoint that forces
`Content-Disposition: attachment`: local files are streamed by Django,
S3 and Cloudinary files are handed out as short-lived presigned URLs.
Neither `services.py` nor `views.py` imports `boto3` or `cloudinary`
directly — only `storage.py` does, which is the entire point of the
abstraction.

Site branding images (logo, favicon, ...) are the one public exception:
they are uploaded under `site-config/` and served without
authentication by `config/views.py::serve_site_asset`, which refuses any
path that normalises out of that prefix.

## Bugs caught by actually running this

- `PackageWriteSerializer` had no validation for the tier+category
  uniqueness constraint — a duplicate would have hit the database
  directly and raised an unhandled 500 instead of a clean 400. Added
  explicit `validate()` logic mirroring the DB constraint.
- A `PrimaryKeyRelatedField(queryset=None)` placeholder (meant to be
  filled in lazily to sidestep an imagined circular import between
  catalog and bookings) failed DRF's own assertion at class-definition
  time — the circular import risk didn't actually exist; bookings
  already imports catalog models directly elsewhere in the same file.
- The significant one: `BookingDetailView` and four other views looked
  up bookings via an unscoped queryset, so a request for someone
  else's private booking would find the row and only get blocked at
  the permission check (403). Added `BookingQuerySet.for_user()` (role-
  dispatching: admin sees everything, developer sees assigned
  bookings, customer sees their own) and used it everywhere a booking
  is looked up by ID, so an unrelated user's request now 404s instead
  — consistent with how an unpublished Package already 404s for
  anonymous visitors, and correct for the same reason: don't confirm a
  private resource's existence to someone with no relationship to it.
- Reusing Part 2's `UserSerializer` (which does a `get_or_create`
  database hit to fetch a profile) nested inside every attachment
  uploader / note author / timeline actor / developer assignment would
  have been a real N+1 problem against the explicit "Optimized
  Queries" requirement — a booking with 20 timeline events would be 20
  extra profile lookups just to render who did what. Added a
  lightweight `PublicUserSummarySerializer` (id/username/full_name/role,
  no profile fetch) to `apps/accounts/serializers.py` instead —
  additive only, doesn't touch anything Part 2 built.

## Design choice: "Booking Status" lives inside Booking Details

The spec lists "Booking Status" as its own page alongside "Booking
Details." Implemented as a prominent Timeline section embedded in the
booking detail page rather than a separate route — the same pattern
virtually every real order-tracking UI uses (a shipment tracker or
milestone view is a section of the order page, not a destination you
navigate to separately). A dedicated `GET .../timeline/` API endpoint
still exists independently (paginated, for a booking with a long
history), it's just consumed inline rather than routed to its own URL.

---

# Part 6: Razorpay Payment Foundation

## How a payment moves

1. The customer opens `/bookings/<id>/payment`. The page asks the
   backend for the **summary** (`GET /api/payments/bookings/<id>/summary/`)
   and shows it as given: the totals, the advance/final split
   (`advance_percent` / `final_percent`), the progress, and whether
   *this viewer* may pay. The browser recalculates nothing.
2. **Pay** calls `POST .../advance/order/` (or `.../final/order/`). The
   backend freezes the agreed price once (`ProjectPriceSnapshot`, so a
   later catalog price change cannot move a payment in flight), works
   out the amount in `Decimal`, converts it to paise in `money.py`,
   creates the Razorpay order, and returns the order id, the amount and
   the **public** Key ID.
3. Razorpay Checkout opens. Its success callback hands the
   `(order_id, payment_id, signature)` triple to `POST .../verify/`. The
   backend checks the signature, then fetches the payment from Razorpay
   and compares order, amount, currency and status before it records
   anything as paid. A Checkout "success" in the browser means "now go
   verify", never "paid".
4. Razorpay's **webhook** (`POST /api/payments/webhook/`) is the second,
   independent source of truth — it still records a payment when the
   customer closes the tab right after paying. Verification and webhook
   go through the same state machine (`payments/lifecycle.py`) and are
   both idempotent: verifying twice is harmless, and each webhook is
   recorded once, keyed on Razorpay's `x-razorpay-event-id`
   (`WebhookEvent`). Part 7 adds a third source, the status refresh, and
   routes all three through one settlement service (see Part 7 below).

Payment instrument data (card, UPI, bank details) is never stored: only
identifiers, amounts and statuses. The Key *Secret* and the webhook
secret live only in `PaymentConfiguration` (encrypted at rest with
`CONFIGURATION_ENCRYPTION_KEY`) and never reach the browser; the Key ID
comes back in each order response rather than from a build-time
`NEXT_PUBLIC_` variable, so switching Sandbox/Live needs no redeploy.

## Money rules

- All amounts are `Decimal`; paise only exist at the Razorpay boundary
  (`money.to_paise`). A payment is **advance 50% / final 50%**
  (`PaymentCalculationService.ADVANCE_PERCENT`); the frontend reads the
  split from the summary and never hard-codes it.
- Razorpay refuses orders under 100 paise (`money.MIN_ORDER_PAISE`).
  Both halves of the split must clear it *before* a price is frozen, so
  a package priced too low is reported as "not payable" instead of being
  frozen into a snapshot that could never be paid.
- One currency is used for every package. It comes from Payment
  Settings, is limited to two-decimal currencies, and fails closed if
  the stored value is anything else.
- The database backs the rules the code states: amounts must be
  positive (`CheckConstraint`s) and a payment has at most one *live*
  order (`unique_active_order_per_payment`), so two near-simultaneous
  clicks cannot both create one.

## Setting up Razorpay

1. In **Admin → Integrations → Payment Settings** enter the Key ID, Key
   secret and Webhook secret, choose **Sandbox** (test keys, `rzp_test_…`) or
   **Live** (`rzp_live_…`), and turn payments on only once a
   Sandbox checkout has worked end to end. The `RAZORPAY_*` variables in
   `backend/.env.example` only seed the first row on `migrate`.
2. In the Razorpay Dashboard add a webhook pointing at
   `https://<your-api-host>/api/payments/webhook/` with the same
   secret, and subscribe it to `payment.authorized`, `payment.captured`,
   `payment.failed`, `refund.created`, `refund.processed` and
   `refund.failed`. (`order.paid` is accepted and recorded but not acted
   on, so subscribing to it is optional; any other event is recorded as
   "unhandled" and ignored.) In Codespaces the forwarded API port must be
   public for Razorpay to reach it, and its host added to
   `DJANGO_DEV_EXTRA_ALLOWED_HOSTS` (see `PAYMENTS.md`).
3. Set **Payment Capture to Automatic** in the Dashboard. This app never
   calls Razorpay's capture endpoint, and it counts a payment as paid
   only once Razorpay reports it *captured*. Under manual capture every
   customer payment would stay "authorized" — the project would never
   show as paid — until Razorpay refunded it automatically after its
   capture window. Capture mode is an account-level Razorpay setting, so
   the app documents it here rather than trying to override it per
   order.

## Keeping payments honest: reconciliation and manual review

A webhook can be lost and a browser can drop mid-verification, so a
payment can drift from what Razorpay holds. Two things look for that,
and **neither changes a status or an amount** — they only record, and a
person decides:

- `python manage.py reconcile_payments` checks the payments that have been
  waiting a while (default: untouched for 30 minutes, newer than 7 days,
  at most 100 a run) against Razorpay. Schedule it, for example every
  15 minutes from cron or the platform's scheduled-job feature:
  `*/15 * * * * cd /app/backend && python manage.py reconcile_payments`.
  A disagreement writes a `RECONCILIATION_MISMATCH` audit event and sets
  `Payment.needs_review`; a clean check logs nothing per payment (since
  Part 7 each run writes one `RECONCILIATION_OK` entry saying that it
  happened — the admin screen's "last checked"), so a frequent schedule
  does not flood the audit trail.
- The same flag is set the moment a verification, a webhook or a refund
  report does not add up: an amount or currency that differs from the
  order, a status change the state machine forbids, a refund that
  contradicts what is recorded, or more than one paid order for the
  same payment.

Admins work the queue in **Admin → Payments** (the *Reconciliation
required* chip, or the *Needs review* badge on a row): *Details*
shows the Razorpay orders, transactions, refunds and the full audit
trail; *Check with Razorpay* re-runs the comparison for that payment;
*Mark reviewed* clears the flag and **requires a written note**. Each of
those actions is recorded with the admin's identity. The Django admin
shows the same models read-only, and `PaymentEvent` rows are append-only
(saving over or deleting one raises).

## Who sees what

- **Customer / Admin** get the full status and summary shapes.
- **Assigned developer** gets a narrower shape from the same endpoints
  (`DeveloperPaymentStatus` / `DeveloperPaymentSummary`): which phases
  are paid and their status, with no amounts, currency, payment ids,
  gateway state or failure detail. They have no payment page
  (`/bookings/<id>/payment` is for customers and admins; `RequireRole`
  sends a developer to `/access-denied`), only the small status panel on
  the project page. The allow-list is `_sees_financial_detail` in
  `payments/views.py`, so a role added later sees the narrow shape until
  someone adds it on purpose.
- A customer-facing failure message is either one of the app's fixed
  sentences or, for a payment Razorpay itself reports as failed,
  Razorpay's own `error_description` (Razorpay words it for the
  customer); never an exception message. The technical detail (an
  exception's type and message, codes) goes only into the admin-only
  audit event metadata.

## Operations

- `NUM_PROXIES` (production, default 1) is how many reverse proxies sit
  in front of Django. DRF's per-address throttles read the
  `X-Forwarded-For` entry that many hops from the end; with it unset a
  caller could dodge a throttle by sending its own header. Raise it if a
  CDN or load balancer sits in front of nginx.
- Throttles: `payment_action` 20/min per user on order creation,
  verification and the admin Razorpay check; `payment_refresh` 20/min per
  user on the customer's "check status" call (Part 7); `payment_webhook`
  300/min per calling address (its own scope so a busy day cannot make
  Razorpay's retries get refused). All three are in `REST_FRAMEWORK` in
  `config/settings/base.py`.

## Known items carried forward on purpose (Part 6)

- **A refunded payment is a dead end for the customer.** `REFUNDED` is a
  terminal state: the booking will not accept a new payment for that
  phase and the page tells the customer to contact support. Refund
  initiation, wallet credit and anything that moves money back is a
  later part; this one only records refunds Razorpay reports.
- **The bundled nginx and the Admin Panel share `/admin/`.**
  `deployment/nginx/nginx.conf` sends every `/admin/` request to Django
  (the built-in Django admin is mounted there), but the Next.js Admin
  Panel's pages (`/admin/payments`, `/admin/payment-settings`, …) live
  under the same prefix, so behind that nginx config they would reach
  Django and 404. It predates this part and the fix changes a URL
  Part 1 documented (mount the Django admin somewhere else, such as
  `django-admin/`, and change the nginx `location` to match), so it is
  recorded here rather than done silently. Local development and
  Codespaces are unaffected: Next.js serves `/admin/*` itself and only
  `/api/*` is proxied.
- **`WebhookEvent.payload` keeps Razorpay's payload as received**, which
  for payment events can include the payer's email and phone. It is only
  reachable by admins; how long to keep it is a deployment decision.
- **Razorpay's live API cannot be reached from the development
  sandbox this part was built in.** Every Razorpay call is covered by
  tests against a faked client, and the signature and webhook checks run
  against Razorpay's real HMAC scheme, but a Sandbox checkout against
  real test keys still has to be done once by whoever configures the
  account (step 1 above) before payments are switched on.

---

# Part 7: Payment Verification and the 50/50 Workflow

Part 6 built the Razorpay foundation. Part 7 makes the money trustworthy
and ties it to the project: one calculation, one frozen set of terms,
one state machine that every source of payment news goes through, and a
project that completes only on verified backend state.
[`PAYMENTS.md`](PAYMENTS.md) is the operating guide (Test Mode setup,
webhooks, the lifecycle, go-live); this section records how it is built
and why.

## One state machine, three sources of news

The backend can learn that a payment succeeded in three ways: the
customer's checkout verification, Razorpay's webhook, and the customer's
status refresh (a button, plus a bounded poll while a payment is
unconfirmed). Each validates what is specific to its own channel — the
checkout signature and an order that belongs to this customer; the
webhook's HMAC over the raw body and its event id; the refresh's own
fetch of the order's payments from Razorpay — and then hands a
*validated observation* to `PaymentSettlementService`
(`record_payment`, `record_failure`, `record_pending`). That class is the
only code that writes a payment's status from gateway news. It:

- takes the row locks in one fixed order, payment then order, and
  re-reads the payment under them, so two channels racing can neither
  deadlock nor act on a stale read;
- records the Razorpay payment once (`PaymentTransaction.razorpay_payment_id`
  is unique) and applies the move through `lifecycle.TRANSITIONS`;
- never un-pays: a late `payment.failed`, or a failure of a superseded
  order, is recorded and changes nothing; a second capture against a
  phase that is already paid is kept and flagged as a possible double
  charge;
- flags rather than guesses: an amount or currency that differs from the
  order, a Razorpay payment already recorded against a different order,
  or a move the state machine forbids becomes a `RECONCILIATION_MISMATCH`
  entry plus `Payment.needs_review` — never a changed status or amount.

Once the money is committed, `PaymentFinalizationService` works out what
it means for the project. That is a separate step on purpose: the
payment is a fact the moment Razorpay confirms it, and the project
catching up may fail and be repeated — by the next refresh, a later
webhook, the delivery hook or `reconcile_payments` — without ever
risking the money record. Each step is safe to run twice.

## Frozen terms and the calculation

- `ProjectPriceSnapshot` holds all of a project's agreed terms: price,
  currency, the advance percentage, the advance and final amounts and the
  package they came from. It is written once, at the first order, and
  cannot be changed or deleted. Migrations `0005`–`0007` add the new
  columns as nullable, back-fill every existing snapshot at 50/50 from
  its own agreed price, then make the amounts mandatory and add database
  constraints (positive parts, a split between 1 and 99%, and parts that
  add up to the price).
- `PaymentCalculationService` is the one place amounts are worked out.
  The **advance** is the snapshot's advance amount. The **final** is the
  *remaining balance*: the agreed price minus what has been verified as
  paid (settled payments only), never below zero — which is the
  snapshot's final amount whenever the advance was paid in full. The
  advance percentage defaults to 50 and is stored on each snapshot, so
  changing the default later cannot move a project that already has
  terms.
- The browser never supplies an amount: the order endpoints take no body
  and the verify endpoint reads three strings.

## What the customer is shown

`lifecycle.display_state` is the one function that turns a payment
(status, review flag, whether the phase is due) into one of nine display
states — Not due, Due, Processing, Verification pending, Paid, Failed,
Cancelled, Reconciliation required and Refunded — and the backend sends
it with every payment. The frontend renders it, together with `is_paid`
and `*_can_pay`, and never maps a raw status to a label, so it cannot
invent a "Paid". (The specification names eight states; a fully
refunded phase is neither paid nor failed, so it gets a ninth.) Money that
was received always shows as Paid, even when the payment is flagged: a
flag does not un-pay a customer. The project's one-line position —
Advance pending, Advance paid, Final payment pending, Fully paid — plus
which phases are paid is all a developer sees.

## Work and completion follow verified state

- **Work.** A settled advance is what makes a project eligible
  (`PaymentCalculationService.is_work_eligible`, which is also what
  `ProjectLifecycleService.start_project` asks). The payment code never
  moves the project itself.
- **Final payment** is payable from `ready_for_delivery` or `delivered`,
  once the advance is settled. Nothing is payable on a completed project,
  whatever the payment rows say.
- **Completion.** `ProjectCompletionService.complete_if_ready` completes
  a project through the existing state machine
  (`BookingService.transition_status`) when it is `delivered`, a delivery
  is on record, the whole agreed price is accounted for by settled
  payments and no payment of the project is waiting for review. It locks
  the booking row and re-reads its status, so every trigger — the final
  payment settling through any channel, `DeliveryService.submit_delivery`,
  an admin closing a review that was holding the project, the customer's
  refresh, the `reconcile_payments` sweep — produces exactly one
  completion, one set of timeline entries and one set of notifications.
  A checkout "success" in the browser is never a trigger.

## The ledger and reconciliation

`PaymentEvent` is the append-only ledger. Part 7 adds the rest of its
vocabulary (`PAYMENT_ATTEMPTED`, `PAYMENT_AUTHORIZED`,
`SIGNATURE_VERIFIED`, `SIGNATURE_FAILED`, `WEBHOOK_DUPLICATE`,
`AMOUNT_MISMATCH`, `CURRENCY_MISMATCH`, `FINAL_PAYMENT_ELIGIBLE`,
`PROJECT_PAYMENT_COMPLETED`) beside the Part 6 names, which stay as they
are because renaming a stored value would rewrite history. The
specification's `PAYMENT_CAPTURED`, `PAYMENT_FAILED` and
`RECONCILIATION_REQUIRED` are the stored `CAPTURED`, `FAILED` and
`RECONCILIATION_MISMATCH` (together with `Payment.needs_review`);
`PAYMENTS.md` has the full mapping.

`reconcile_payments` now first completes any delivered, fully paid
project that a crash left half-done (that needs no gateway), then checks
in-flight payments as before, and writes one `RECONCILIATION_OK` entry
per run. Its findings carry a code (`internal_paid_razorpay_differs`,
`razorpay_captured_internal_pending`, `amount_mismatch`,
`currency_mismatch`, `missing_internal_transaction`,
`duplicate_transaction`) and still only record: a check never changes a
status or an amount. A payment under review blocks a new order for its
phase, and blocks the project completing, until an admin marks it
reviewed with a note.

## Frontend

- Routes: `/bookings/<id>/payment` (customers and admins — an admin can
  look, not pay), `/dashboard/payments` and `/dashboard/payments/<paymentId>`
  (customers), `/admin/payments`. A developer gets a status panel on the
  project page and nothing else.
- `payment-phase-section.tsx` renders one phase and is the single place
  where money received wins: `isPaid` (the backend's `is_paid`, or a Paid
  display state) decides the state that is shown, so a paid phase is never
  also pending, failed or cancelled. Buttons are disabled while an action
  is in flight, so a double click makes one request, and a page refresh
  mid-payment shows what the backend says rather than remembered state.
- `usePaymentPolling` asks the backend again every 6 seconds, at most 10
  times, one request at a time (a chain of timeouts rather than an
  interval), and only for customers; the backend allows 20 refreshes a
  minute. After that the customer's own *Check Status* button is what is
  left.
- Source-level tests (`payment-source-security.test.ts`) fail if payment
  UI code holds a secret, does arithmetic or parsing on money, derives
  "paid" from a raw status, writes to the console or to storage, injects
  HTML, or loads a script from anywhere but Razorpay Checkout.

## Database integrity

Beyond Part 6's rules: one `Payment` per booking and phase; positive
payment, order and snapshot amounts; at most one live order per payment;
unique Razorpay order ids, payment ids and webhook event ids; the
snapshot constraints above; and `PROTECT` on the foreign keys from
payments to bookings, customers, orders, transactions and refunds, so
deleting a booking or a user cannot take payment history with it.
`PaymentEvent` and `ProjectPriceSnapshot` refuse updates and deletes in
the model, and every payment model is read-only in the Django admin.
Django declares these foreign keys without `ON DELETE` actions and carries
out `PROTECT`, `CASCADE` and `SET_NULL` itself, so in PostgreSQL every one
of them is `NO ACTION`: a hand-written `DELETE` of a row that is still
referenced is refused by the database at commit. Two links are `SET_NULL`
on purpose — a ledger entry's `actor` and a price snapshot's `package` —
so removing an admin or developer account, or a package, blanks that link
and keeps the history. A customer who has payments cannot be deleted.

## Operations (Part 7)

- `DJANGO_DEV_EXTRA_ALLOWED_HOSTS` (development only) adds hostnames to
  the localhost ones, for receiving a webhook through a tunnel. It is
  deliberately not the production `DJANGO_ALLOWED_HOSTS`, so a `.env`
  copied from the example cannot lock localhost out.
- Schedule `reconcile_payments` and watch `WebhookEvent` rows that carry
  an error: Razorpay disables a webhook that keeps failing for 24 hours.
  Both are covered, with Razorpay's own rules, in `PAYMENTS.md`.

## Known items carried forward on purpose (Part 7)

- **Paying the final amount completes a delivered project.** The
  specification completes a project on verified backend state, not on the
  checkout, so settling the final payment of a delivered project is
  treated as accepting the delivery (`ProjectDelivery.accepted_at` is
  set), and a project paid ahead of delivery completes the moment it is
  delivered. The customer is told so (`completes_on_delivery`), but a
  customer who wants to ask for a revision has to do it before the
  balance is settled.
- **Refunds are recorded, not started.** A processed refund moves a
  payment to Partially refunded or Refunded and the ledger records it, but
  nothing here initiates one; `REFUNDED` stays a dead end for the
  customer, as in Part 6.
- **Immutability is enforced by the application, not by the database.**
  `PaymentEvent` and `ProjectPriceSnapshot` raise on update and delete,
  and the Django admin offers no change or delete. There are no database
  triggers, so a queryset `update` or `delete`, or the cascade from
  deleting a `Payment` (`PaymentEvent.payment` is `CASCADE`), would
  bypass the model's own checks; nothing in the project does either.
- **The concurrency tests prove the most on PostgreSQL.** The test
  settings use in-memory SQLite, which serialises writers, so the
  row-lock tests only demonstrate the locking on PostgreSQL. Run the
  payments suite against a throwaway PostgreSQL server before a release
  (`PAYMENTS.md`, "Testing").
- **The Next.js dev proxy and trailing slashes.** In a local test of
  this repository's `next.config.ts`, Next.js 16.2.11's `/api` proxy
  dropped the trailing slash from forwarded requests, which the webhook
  endpoint needs. Razorpay should therefore be pointed at Django directly
  (`PAYMENTS.md`, "Test webhooks on your own machine"). Worth confirming
  in a real Codespace; not changed here because it is outside this part.
- **One secret per webhook.** Only a single webhook secret is stored, so
  an older request that Razorpay retries after a rotation fails
  verification and is retried until it ages out; `reconcile_payments`
  covers anything that was missed.
- **Pre-existing, unchanged, and outside this part:** the bundled nginx
  config sending every `/admin/` request to Django (see Part 6), and the
  question of how long to keep `WebhookEvent.payload`.