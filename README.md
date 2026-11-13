# CraftLaunch

A marketplace connecting customers who need a website built with
developers who build them: customers submit requirements, choose a
package, pay an advance, and track the project through delivery and
revisions; developers accept work, manage the timeline, and deliver it;
admins configure everything else — site branding, storage provider,
payment settings, and theme — from a single Admin Panel.

**This repository is at Part 6: Razorpay Payment Foundation.** Accounts
and sessions, the package catalog, bookings through acceptance,
timeline, milestones, revisions and delivery, the Admin Panel's global
settings, and Razorpay payments (an advance and a final payment per
project, verified server-side and by webhook) are all live. Refunds are
recorded when Razorpay reports them but cannot be started from here yet
— see [Pending features](#pending-features).

## Tech stack

| Layer     | Choice                                                          |
| --------- | ---------------------------------------------------------------- |
| Frontend  | Next.js 16 (App Router), TypeScript, Tailwind CSS v4, shadcn/ui |
| Backend   | Django 6.0, Django REST Framework                               |
| Database  | PostgreSQL (Neon)                                               |
| Cache     | Redis (rate limiting / throttling)                               |
| Storage   | AWS S3 or Cloudinary, admin-switchable (abstraction live since Part 3) |
| Payments  | Razorpay — Orders, Checkout and signed webhooks (Part 6)        |
| Auth      | JWT + refresh tokens (httpOnly cookie), role-based access        |

## Folder structure

```
craftlaunch/
├── frontend/       Next.js app (App Router, TypeScript, Tailwind, shadcn/ui)
├── backend/        Django project + REST API
│   └── apps/
│       ├── accounts/       Users, roles, profiles, JWT auth and sessions (Part 2)
│       ├── core/           Shared abstract model mixins (Part 3)
│       ├── catalog/        Categories, types, packages, features (Part 3)
│       ├── bookings/       Bookings, attachments, timeline, lifecycle (Parts 3, 5)
│       ├── configuration/  Admin-editable site, storage, email and payment settings (Part 4)
│       └── payments/       Razorpay orders, verification, webhooks, reconciliation (Part 6)
├── shared/         Cross-language constants, types and test contracts
├── deployment/     Dockerfiles, docker-compose, nginx
├── docs/           Architecture notes
├── scripts/        setup.sh, dev.sh
└── .github/        CI workflow
```

## Quick start (without Docker)

```bash
./scripts/setup.sh   # installs both stacks' dependencies
# edit backend/.env — set DATABASE_URL (Neon) and REDIS_URL
./scripts/dev.sh      # runs both dev servers; Ctrl+C stops both
```

Frontend: http://localhost:3000 · Backend: http://localhost:8000/api/health/

Create the first Super Admin (only way to create further Admin
accounts — see `docs/ARCHITECTURE.md`):

```bash
cd backend && ./venv/bin/python manage.py createsuperuser
```

## Quick start (Docker)

```bash
cp frontend/.env.example frontend/.env.local
cp backend/.env.example backend/.env
# edit backend/.env — set DATABASE_URL and DJANGO_SECRET_KEY
docker compose -f deployment/docker-compose.yml up --build
```

## Taking payments

Payments are off until an admin turns them on. In **Admin → Payment
Settings** enter the Razorpay keys, choose Sandbox or Live, and add the
webhook in the Razorpay Dashboard, with Payment Capture set to
Automatic. The exact URL, events and the reconciliation job are in the
"Part 6" section of [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
Never commit real keys: `backend/.env` and `frontend/.env.local` are
gitignored and the `.env.example` files document every variable.

## Running the test suites

```bash
# Backend (hermetic SQLite settings; CI also migrates a real Postgres)
cd backend
DJANGO_SETTINGS_MODULE=config.settings.test ./venv/bin/python manage.py test

# Frontend
cd frontend
npm run lint && npm test && npm run build
```

The backend suite covers authentication and session revocation, role
permissions, the catalog, bookings and the project lifecycle, the
settings API, and the payment flow end to end: amount and paise
handling, price snapshots, order creation and ownership checks,
signature and amount/currency verification, duplicate orders and
verifications, webhook signing and idempotency, refunds, state
transitions, reconciliation and the manual-review workflow, and what
each role is allowed to see. The frontend suite covers the payment
page and its states, the admin payments screen, booking-name
validation (against the same accept/reject cases the backend runs, in
`shared/contracts/`) and money formatting.

## Documentation

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — settings structure,
  environment variables, deployment topology, JWT/cookie design, role
  isolation, the catalog/booking data model, the storage abstraction,
  and (Part 6) how a payment moves, Razorpay setup, reconciliation and
  what is carried forward on purpose.
- [`shared/README.md`](shared/README.md) — why constants are
  duplicated across `frontend/` and `backend/`, how the shared test
  contracts keep the two sides in step, and when that should change.

## Pending features

Not built yet: starting a refund from the platform (refunds Razorpay
reports are recorded, nothing here initiates one), wallet and
withdrawals, commission, chat, WhatsApp notifications, the blog,
support tickets, reviews, and paid bug-fix rebooking.