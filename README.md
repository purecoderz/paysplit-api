# PaySplit API

Backend for PaySplit, a salary splitter: incoming salary is routed automatically into savings and transfers to other people by rules the user defines. This repository is the API and engine consumed by separate web and mobile clients.

> **Status: live & submission-ready (Stages 1–8 complete).**
> **Live API:** https://paysplit-api-k4dl.onrender.com · **Swagger UI:** https://paysplit-api-k4dl.onrender.com/docs · **Postman Docs:** https://documenter.getpostman.com/view/37428098/2sBYPy1Wco · **Health:** https://paysplit-api-k4dl.onrender.com/health
> **Implemented:** authentication (JWT + rotating refresh tokens with reuse lockdown, 6-digit OTP verification/reset), user profile & tier limits, Nigerian KYC (BVN/NIN + selfie liveness via Dojah sandbox), immutable audit log, double-entry ledger core, wallets, beneficiaries, split rules, Paystack adapter (`PaymentProvider`), dedicated salary account (DVA) provisioning, HMAC-SHA512 pay-in & transfer webhooks, split engine (auto-split on confirmed pay-in, manual `Run Now` + preview, immutable execution snapshots), outbound transfers with reconcile-before-retry & `APScheduler`, Admin RBAC API (including test pay-ins and reconciliation), Dashboard, ledger-backed Transaction History & Receipts (JSON/PDF), reconciled CSV/PDF Statements, post-commit deduped transactional emails via Resend, OpenAPI/Postman/cURL demo artifacts, and Render + Neon deployment config.

## Stack

Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy 2 · Alembic · Pydantic v2 · Argon2id · PyJWT · httpx2 · Resend (email) · Dojah sandbox (KYC) · Paystack sandbox (payments) · pytest.

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in the values
```

### Environment variables

| Variable | Required | Default | Notes |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | Yes | — | PostgreSQL URL (`postgresql+psycopg2://...`). |
| `DATABASE_URL_TEST` | Tests | — | Separate database for `pytest`; must differ from `DATABASE_URL` (enforced so test teardown can never drop the main DB). |
| `SECRET_KEY` | Yes | — | HMAC secret for JWTs and OTPs, at least 32 bytes (`openssl rand -hex 32`). |
| `KYC_HASH_KEY` | Yes | — | Separate secret (at least 32 bytes) for hashing BVN/NIN, so rotating `SECRET_KEY` never orphans KYC records. |
| `RESEND_API_KEY` | Prod | `""` | Resend API key for transactional email. |
| `EMAIL_FROM` | Prod | `PaySplit <noreply@example.com>` | Sender on your verified Resend domain. |
| `DOJAH_APP_ID` | KYC | `""` | Dojah Application ID (`AppId` header). |
| `DOJAH_SECRET_KEY` | KYC | `""` | Dojah secret key (`Authorization` header, raw, no `Bearer`). |
| `DOJAH_BASE_URL` | No | `https://sandbox.dojah.io` | Sandbox host; live is `https://api.dojah.io`. |
| `PAYSTACK_SECRET_KEY` | Payments | `""` | Paystack secret key (`sk_test_...` for sandbox). |
| `PAYSTACK_BASE_URL` | No | `https://api.paystack.co` | Paystack API base URL. |
| `PAYSTACK_WEBHOOK_SECRET` | No | `""` | Optional webhook HMAC-SHA512 secret override; falls back to `PAYSTACK_SECRET_KEY`. |
| `PAYSTACK_PREFERRED_BANK` | No | `test-bank` | Preferred DVA bank slug (`test-bank` in sandbox; e.g. `wema-bank` / `titan-paystack` in live). |
| `PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK` | No | `false` | Explicit opt-in for Paystack Starter/Test accounts that return `403 feature_unavailable` on `/dedicated_account`. Only ever active on `sk_test_` keys; strictly blocked on `sk_live_`. |
| `PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK` | No | `false` | Explicit opt-in for Paystack Starter/Test accounts that restrict `/transfer`. Only ever active on `sk_test_` keys; strictly blocked on `sk_live_`. |
| `ALGORITHM` | No | `HS256` | JWT algorithm (`HS256`/`HS384`/`HS512`). |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | `30` | Access token lifetime. |
| `REFRESH_TOKEN_EXPIRE_DAYS` | No | `7` | Refresh token lifetime. |
| `EMAIL_VERIFICATION_EXPIRE_MINUTES` | No | `60` | Email verification code lifetime. |
| `PASSWORD_RESET_EXPIRE_MINUTES` | No | `30` | Password reset code lifetime. |
| `CORS_ORIGINS` | No | `*` | `*` or a comma-separated origin list. Safe with `*` because auth uses Bearer headers, not cookies. |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | Seed | — | Used by the admin seed script. |
| `ADMIN_FIRST_NAME`, `ADMIN_LAST_NAME` | No | `PaySplit`, `Admin` | Seeded admin name. |

Secrets live only in `.env`, which is git-ignored.

## Run

```bash
alembic upgrade head                      # create tables
python -m app.scripts.seed_admin          # optional: seed an admin (ADMIN_* vars)
uvicorn app.main:app --reload             # development
```

OpenAPI docs: `http://localhost:8000/docs` (spec at `/openapi.json`). Health check: `GET /health` (`200` or `503` if the database is unreachable).

### Production (Render + Neon)

This repository includes a [`render.yaml`](render.yaml) Blueprint pre-configured for **Render** (free Web Service) + **Neon** (managed PostgreSQL):

1. Create a PostgreSQL database in **Neon** and copy the pooled or direct connection string using the `postgresql+psycopg2://...` driver prefix with `?sslmode=require`.
2. In **Render**, create a new **Blueprint** (or Web Service) from this repository.
3. Set the required environment variables in the Render dashboard (`DATABASE_URL`, `RESEND_API_KEY`, `EMAIL_FROM`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`, `PAYSTACK_SECRET_KEY`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`; `SECRET_KEY` and `KYC_HASH_KEY` are auto-generated by `render.yaml`).
4. `preDeployCommand` automatically runs `alembic upgrade head` on every deploy. After the first deploy, run `python -m app.scripts.seed_admin` once in the Render Shell (or locally against `DATABASE_URL`) to bootstrap the admin account.
5. Verify `GET https://<your-service>.onrender.com/health` returns `{"status": "ok", "database": "connected"}`.

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1 \
  --proxy-headers --forwarded-allow-ips="<proxy ip>"
```

- **Client IP behind a proxy.** Without `--proxy-headers --forwarded-allow-ips`, every user shares the reverse proxy's IP and therefore one rate-limit bucket. On Render, the container port is only reachable through Render's managed edge proxy, so `render.yaml` uses `--forwarded-allow-ips="*"`. On a self-hosted VPS (e.g. Caddy/Nginx), set `--forwarded-allow-ips` to the exact proxy IP (e.g. `127.0.0.1`).
- **One worker (`--workers 1`).** Rate limits and the in-process `APScheduler` reconciliation loop run per process, and a single worker suits Argon2id's memory profile on free-tier hosts.

## OpenAPI, Postman & Demo Script

- **OpenAPI 3.1 spec:** [`openapi.json`](openapi.json) (also served live at `/openapi.json` and `/docs`).
- **Postman Collection (v2.1):** [`postman/paysplit-api.postman_collection.json`](postman/paysplit-api.postman_collection.json) (published live docs: https://documenter.getpostman.com/view/37428098/2sBYPy1Wco) — covers the complete end-to-end demo flow with automatic variable capture (`access_token`, `admin_token`, `wallet_id`, `beneficiary_id`, `transaction_id`, etc.).
- **cURL Demo Script:** [`scripts/demo_flow.sh`](scripts/demo_flow.sh) — runnable shell walkthrough of Register → Verify → Profile → KYC → Salary Account → Wallets/Beneficiary/Rules → Admin Test Pay-In → Dashboard, History, PDF Receipt & CSV/PDF Statements (requires `curl` and `jq`):
  ```bash
  BASE_URL=https://paysplit-api-k4dl.onrender.com \
  USER_EMAIL=you@example.com \
  ADMIN_EMAIL=admin@yourdomain.com \
  ADMIN_PASSWORD='your_admin_password' \
  SELFIE_PATH=/path/to/selfie.jpg \
  bash scripts/demo_flow.sh
  ```
- **Paystack Demo Bank (Real Test DVA Pay-Ins):** With a DVA-enabled Paystack test account and your Test Webhook URL set to `https://paysplit-api-k4dl.onrender.com/api/v1/webhooks/payments/paystack`, you can transfer directly into any provisioned test DVA via [Paystack Demo Bank](https://demobank.paystackintegrations.com/) to trigger real signed `charge.success` (`dedicated_nuban`) webhooks end to end. `POST /api/v1/admin/pay-ins` also routes through the exact same webhook handler.

## Tests

```bash
pytest
```

Tests run against a real PostgreSQL database (`DATABASE_URL_TEST`), not SQLite, so `CHECK` constraints, unique indexes and JSONB behave as in production. Email and KYC providers are replaced with fakes in the end-to-end tests, and the Dojah adapter is tested against mocked HTTP responses.

## API overview (`/api/v1`)

Auth is `Authorization: Bearer <access_token>`. Request bodies are JSON, except the selfie upload.

| Area | Endpoints |
| :--- | :--- |
| Auth | `POST /auth/register`, `/auth/verify-email`, `/auth/resend-verification`, `/auth/login`, `/auth/refresh`, `/auth/logout`, `/auth/forgot-password`, `/auth/reset-password`; `GET /auth/me` |
| Profile | `GET /users/me`; `PUT` and `PATCH /users/me/profile`; `PUT /users/me/salary-day` |
| KYC | `GET /kyc/requirements`, `GET /kyc/status`, `POST /kyc/identity`, `POST /kyc/liveness` |
| Salary Account | `POST /salary-account/provision` (KYC-gated), `GET /salary-account` |
| Wallets | `POST /wallets`, `GET /wallets`, `GET /wallets/{id}`, `PATCH /wallets/{id}`, `DELETE /wallets/{id}` |
| Beneficiaries & Banks | `GET /banks`, `POST /beneficiaries/resolve-account`, `POST /beneficiaries`, `GET /beneficiaries`, `GET /beneficiaries/{id}`, `PATCH /beneficiaries/{id}`, `DELETE /beneficiaries/{id}` |
| Split Rules | `POST /split-rules`, `GET /split-rules`, `GET /split-rules/{id}`, `PATCH /split-rules/{id}`, `DELETE /split-rules/{id}`, `POST /split-rules/{id}/activate`, `/pause`, `/resume` |
| Splits | `POST /splits/run-now/preview` (KYC-gated), `POST /splits/run-now` (KYC-gated + `Idempotency-Key`), `GET /splits`, `GET /splits/{id}` |
| Dashboard | `GET /dashboard` (separated salary received, successful allocations, wallet balances, remaining collection, in-transit) |
| Transactions & Statements | `GET /transactions`, `GET /transactions/{id}`, `GET /transactions/{id}/receipt` (`format=pdf\|json`; `409` if non-completed), `GET /statements` (`format=csv\|pdf`, ledger-reconciled) |
| Admin | `POST /admin/auth/login`, `GET`/`PATCH /admin/me`, `GET /admin/overview`, `GET /admin/users`, `GET /admin/users/{id}`, `GET /admin/salary-transactions`, `POST /admin/pay-ins` (`Idempotency-Key`), `GET /admin/pay-ins`, `GET /admin/reconciliation`, `POST /admin/reconciliation/run` |
| Webhooks | `POST /webhooks/payments/{provider}` (HMAC-SHA512 verified, idempotent) |
| System | `GET /health` |

Contract notes for client teams:

- **Tokens.** Access JWT (30 min) and opaque refresh token (7 days). Refresh tokens are single-use and rotated. Replaying a rotated token is treated as theft and revokes all of that user's refresh tokens. Only SHA-256 digests are stored.
- **Email verification and password reset** use 6-digit codes (60 and 30 min). They are stored as HMAC digests and burned after 5 wrong guesses. No frontend URLs are involved, so web, mobile and Postman all work the same.
- **Password policy.** 8 to 128 characters with at least one upper-case letter, one lower-case letter and one digit.
- **Status codes.** `401` means missing, invalid or expired token (refresh, or sign in again). `403` means email not verified, KYC not approved, or admin only. Configuration endpoints work before KYC approval; only financial execution is blocked.
- **Validation errors.** `422` with `{"detail": [{"type", "loc", "msg"}]}`. `input` and `ctx` are stripped so passwords, IDs and selfies are never echoed.
- **Rate limits** (`429` with `Retry-After`). Public auth routes are limited per client IP, from 5 to 20 requests per minute depending on the route. Authenticated KYC routes are limited per user.
- **Security headers** on every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`. `/auth/*` also sets `Cache-Control: no-store`.
- **Defaults.** Currency `NGN`, timezone `Africa/Lagos`, all money in integer minor units (kobo). `country` currently supports `NG` only; phone numbers are normalized to E.164.

### Profile and tier limits

`expected_salary_day` is `1..31`; months without that day clamp to the last day of the month. It is only an estimate for reminders and never triggers a split by itself. Limits are in kobo:

| Tier | Disburse | Single transfer | Daily | Monthly | Wallet balance |
| :--- | :---: | ---: | ---: | ---: | ---: |
| 0 (unverified) | No | 0 | 0 | 0 | 0 |
| 1 (KYC verified) | Yes | 500,000.00 | 1,000,000.00 | 5,000,000.00 | 10,000,000.00 |
| 2 (enhanced) | Yes | 5,000,000.00 | 10,000,000.00 | 50,000,000.00 | 100,000,000.00 |

### KYC flow

1. Complete the profile (`country`, `phone_number`).
2. `POST /kyc/identity` with `{"id_type": "bvn" | "nin", "id_number": "<11 digits>"}`. The identifier goes to Dojah. Raw BVN/NIN is never stored, only a masked value (`*******1234`) and an HMAC hash. *(Dojah sandbox test values: NIN `70123456789`, BVN `22222222222`.)*
3. `POST /kyc/liveness` as `multipart/form-data` with one file field named `selfie` (JPEG or PNG, up to 5 MB, checked by file signature). Errors: `413` too large, `415` not JPEG/PNG (HEIC from iPhones is rejected, so convert before upload), `422` missing field.
4. When both stages pass, `kyc_status` becomes `approved` and `kyc_tier` becomes `1`. The change is audited and an approval email is sent.

`GET /kyc/status` returns the per-stage status, the masked ID, and a `next_step` enum clients can switch on:
`complete_profile` | `submit_identity` | `retry_identity` | `submit_liveness` | `retry_liveness` | `pending_review` | `contact_support` | `none` (approved users get the string `"none"`, never `null`).
`GET /users/me` returns `next_onboarding_step`: `verify_email` | `complete_profile` | `complete_kyc` | `set_expected_salary_day` | `none`.

`kyc_status` values: `not_started`, `in_progress`, `pending_review`, `action_required`, `approved`, `rejected`, `reverification_required`. A database constraint guarantees `approved` implies `kyc_tier >= 1`.

KYC abuse protection:

- Per user, 5 requests per minute on each KYC route.
- A shared per-user throttle of 5 provider-bound submissions per minute. Early `400`/`409` rejections don't count.
- A cap of 6 attempts per user (`429`, "contact support") to block BVN enumeration. It resets only when an admin sets `reverification_required`.
- Provider failures return `503` (retryable) or `502`, never provider details.

## Architecture

- **Ports and adapters.** Third parties sit behind small interfaces in `app/ports` (`EmailProvider`, `VerificationProvider`, `PaymentProvider`). Adapters in `app/adapters` implement them for Resend, Dojah, and Paystack, and a region router picks the KYC adapter from the user's country. Core services never import a vendor SDK.
- **Layers.** `app/api/v1` (routes and auth/rate-limit dependencies) → `app/services` (business rules) → `app/models` (SQLAlchemy). `app/schemas` is the OpenAPI contract.
- **Double-entry ledger.** `ledger_accounts`, `ledger_journal_entries` and `ledger_postings` store all money movements in `BIGINT` minor units (kobo) with explicit ISO-4217 currency. Balances are always derived from postings, never stored in place. Postgres triggers enforce append-only immutability (`BEFORE UPDATE OR DELETE` blocked) and commit-time balance (`SUM(debits) == SUM(credits)` with matching currency). `post_transaction()` locks all involved accounts `FOR UPDATE` in ascending UUID order, automatically blocks overdrafts on user liability accounts (`user_salary`, `user_wallet`, `transfer_in_transit`), and handles idempotent replays via `PostResult(entry, created)`. Failed transfers are reversed with a new compensating entry linked via `reverses_journal_entry_id` (partial unique index enforces at-most-once reversal).
- **Audit log.** Sensitive actions are written to `audit_logs` with automatic redaction of BVN/NIN, OTPs, passwords, tokens and secrets. Security rejections (failed login, denied admin access) use an independent session so request rollbacks cannot erase them. `actor_id` is `ON DELETE SET NULL` with an `actor_type` snapshot, so history survives user deletion.
- **No plaintext secrets.** Passwords use Argon2id. Tokens use 256-bit random values stored only as SHA-256 digests. Sign-in runs a dummy hash for unknown emails to equalize timing.

## Tool choices and why

*(Also available as a standalone writeup in [TOOL_CHOICES.md](TOOL_CHOICES.md).)*

| Capability | Choice | Why |
| :--- | :--- | :--- |
| Hosting & DB platforms | Render (Web Service) + Neon (PostgreSQL) | Free-tier HTTPS hosting with automatic Git deploys, `preDeployCommand` for Alembic migrations, and managed serverless PostgreSQL on Neon with SSL, real `CHECK`/partial `UNIQUE` constraints, and zero manual server maintenance. |
| Language and framework | Python 3.12 + FastAPI | Native OpenAPI 3.1 generation (separate frontend and mobile teams build against the spec), strict Pydantic v2 validation, clean dependency-injection guards (`CurrentUser`, `VerifiedEmailUser`, `KycApprovedUser`). |
| Database, ORM, migrations | PostgreSQL + SQLAlchemy 2 + Alembic | ACID transactions, row locks (`SELECT ... FOR UPDATE`), `BIGINT` minor units, JSONB audit details, and database `CHECK`/partial `UNIQUE` constraints that keep money and KYC invariants true under concurrency. |
| Password hashing | `pwdlib[argon2]` (Argon2id) | Maintained replacement for `passlib`. Argon2id is memory-hard and avoids bcrypt's 72-byte truncation. |
| JWT | `PyJWT` | Maintained RFC 7519 library, replacing the unmaintained `python-jose`, with strict subject and type validation. |
| HTTP client | `httpx2` | One timeout-enforced client for outbound calls and for `TestClient`, instead of several overlapping HTTP libraries. |
| Email | Resend (verified domain) | Free tier, called over HTTPS (free hosts often block SMTP), native `Idempotency-Key`, and a clear split between retryable and permanent errors. Behind the `EmailProvider` port. |
| KYC (Nigeria) | Dojah sandbox | Free sandbox with BVN, NIN and ML liveness endpoints. Behind `VerificationProvider` and the region router. |
| Payments (Nigeria) | Paystack sandbox | Nigerian bank list, account name resolution, DVA provisioning, HMAC-SHA512 webhooks, and outbound transfers. Behind `PaymentProvider`. |
| File upload parsing | `python-multipart` | Needed by FastAPI for multipart uploads. Clients upload the selfie natively (no base64, about 33% smaller) and the server enforces a 5 MB cap and file-signature check before spending a provider call. |
| Rate limiting | In-house sliding-window limiter | Thread-safe, per IP or per user, with `Retry-After`. Avoids an extra dependency for a single-instance free-tier deployment. Trade-off in limitations below. |
| Background work | FastAPI `BackgroundTasks` + `APScheduler` | Free hosts have no free worker or Redis tier, so email dispatch, retries and pay-cycle jobs run inside one deployment. |
| PDF generation | Pure-Python PDF 1.4 (`app/services/pdf.py`) | Zero extra system/C dependencies (avoids WeasyPrint/Cairo build failures on free hosts) while producing valid, ledger-reconciled PDF receipts and statements with escaped ASCII `NGN` formatting. |
| Tests | `pytest` + real PostgreSQL test database | Exercises real constraints, indexes and transactions instead of hiding bugs behind mocks or SQLite differences. |

## Known limitations and trade-offs

- **Registration reveals existing emails.** `POST /auth/register` returns `409` for an existing email, and the password is hashed only after that check, so timing differs too. Production would instead email the existing owner and return the same response. Other public routes (`resend-verification`, `forgot-password`, `login`) are non-enumerating.
- **Rate limits are per process.** Counters are in memory, reset on restart, and each worker has its own (4 workers means 4x the real limit). Production would use Redis.
- **KYC is passive.** Liveness is a single-image ML check. The selfie is not matched against the BVN/NIN photo and there is no active challenge (blink, turn head). KYC is synchronous, so there is no KYC webhook or OTP step.
- **HEIC uploads are rejected** (`415`); mobile clients should send JPEG or PNG.
- **Dojah adapter tests use mocked responses.** The BVN lookup, NIN lookup and liveness check were also each verified manually against the Dojah sandbox.
- **Paystack Dedicated NUBAN & Transfers on Starter/Test accounts.** Paystack Starter/Test accounts return `403 code=feature_unavailable` on `POST /dedicated_account` and restrict `POST /transfer`. `PaystackPaymentProvider` always calls the real Paystack API first; only when `PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK=true` or `PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK=true` **and** `PAYSTACK_SECRET_KEY` starts with `sk_test_` does it fall back to deterministic sandbox behavior. Both fallbacks are strictly disabled on `sk_live_` keys. Local signed pay-in webhooks can also be tested with `python -m app.scripts.simulate_payin_webhook --account-number <nuban>`.
