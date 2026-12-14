# PaySplit API

PaySplit shares your salary for you as soon as it arrives, into savings and transfers to other people, using rules you set.

This repository is the backend used by the web and mobile apps.

**Try it:** [Live API](https://paysplit-api-k4dl.onrender.com) · [Swagger UI](https://paysplit-api-k4dl.onrender.com/docs) · [Postman docs](https://documenter.getpostman.com/view/37428098/2sBYPy1Wco) · [Health check](https://paysplit-api-k4dl.onrender.com/health)

> **Sandbox project.** It uses Paystack and Dojah test environments. Some Paystack test accounts cannot create virtual accounts or send transfers. You can switch on a [sandbox fallback](#paystack-test-account-limits) that simulates them.

## How it works

Say your salary is **₦100,000** and your rule is **30% to Savings**.

1. Your employer pays into your PaySplit virtual account.
2. Paystack notifies the API with a signed webhook.
3. The API records the salary.
4. The split engine runs your rules in priority order.
5. ₦30,000 moves to Savings and ₦70,000 stays in your Salary Account.

Moving money to a wallet happens inside PaySplit. Sending money to another person goes through Paystack.

## How money stays safe

- **Double-entry ledger.** Every movement has equal debits and credits. Balances are calculated from these records, never typed over.
- **History cannot be edited.** Database triggers block updates and deletes on ledger records. A failed transfer is corrected with a new reversing entry.
- **No double credit.** Duplicates are blocked at the webhook, salary record and ledger levels.
- **No double spending.** Accounts are locked (`SELECT ... FOR UPDATE`) while money moves, always in the same order to avoid deadlocks.
- **No decimal errors.** Money is stored as whole kobo, and percentages are rounded down.

## Features

- Sign up, email verification, login and password reset
- Identity checks (BVN or NIN, plus a selfie)
- Virtual salary account
- Wallets, beneficiaries and split rules
- Automatic split, manual "Run Now" and preview
- Outbound transfers with safe retries
- Dashboard, transaction history, receipts and statements
- Email notifications
- Admin tools, audit log and reconciliation

## Run it locally

You need **Python 3.12** and **PostgreSQL**.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # fill in the values
alembic upgrade head              # create the tables
python -m app.scripts.seed_admin  # optional: create an admin
uvicorn app.main:app --reload
```

Then open http://localhost:8000/docs.

To start, set these in `.env`:

| Variable | What it is |
| :--- | :--- |
| `DATABASE_URL` | `postgresql+psycopg2://...` |
| `SECRET_KEY` | At least 32 bytes (`openssl rand -hex 32`) |
| `KYC_HASH_KEY` | A different secret, at least 32 bytes |

Email, identity checks and payments also need their provider keys.

<details>
<summary>All environment variables</summary>

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `DATABASE_URL_TEST` | none | Needed for tests. Must differ from `DATABASE_URL`. |
| `RESEND_API_KEY` | empty | Needed in production for email. |
| `EMAIL_FROM` | `PaySplit <noreply@example.com>` | A sender on your verified Resend domain. |
| `DOJAH_APP_ID` | empty | Needed for KYC. |
| `DOJAH_SECRET_KEY` | empty | Needed for KYC. Sent without `Bearer`. |
| `DOJAH_BASE_URL` | `https://sandbox.dojah.io` | Live: `https://api.dojah.io` |
| `PAYSTACK_SECRET_KEY` | empty | Needed for payments (`sk_test_...`). |
| `PAYSTACK_BASE_URL` | `https://api.paystack.co` | |
| `PAYSTACK_WEBHOOK_SECRET` | empty | Falls back to the secret key. |
| `PAYSTACK_PREFERRED_BANK` | `test-bank` | Live example: `wema-bank` |
| `PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK` | `false` | Test keys only. |
| `PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK` | `false` | Test keys only. |
| `ALGORITHM` | `HS256` | Also `HS384` or `HS512`. |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `7` | |
| `EMAIL_VERIFICATION_EXPIRE_MINUTES` | `60` | |
| `PASSWORD_RESET_EXPIRE_MINUTES` | `30` | |
| `CORS_ORIGINS` | `*` | Or a comma-separated list. |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | none | Used by the admin seed script. |
| `ADMIN_FIRST_NAME`, `ADMIN_LAST_NAME` | `PaySplit`, `Admin` | |

</details>

## Test a salary payment

**Demo script** (needs `curl` and `jq`). It goes from sign-up to statements:

```bash
BASE_URL=https://paysplit-api-k4dl.onrender.com \
USER_EMAIL=you@example.com \
ADMIN_EMAIL=admin@yourdomain.com \
ADMIN_PASSWORD='your_admin_password' \
SELFIE_PATH=/path/to/selfie.jpg \
bash scripts/demo_flow.sh
```

Other options:

- **Postman:** import `postman/paysplit-api.postman_collection.json`.
- **Admin test pay-in:** `POST /api/v1/admin/pay-ins`.
- **Local signed webhook:** `python -m app.scripts.simulate_payin_webhook --account-number <nuban>`
- **Paystack Demo Bank:** if your test account supports virtual accounts, set the webhook URL to `<your-url>/api/v1/webhooks/payments/paystack` and pay through [Demo Bank](https://demobank.paystackintegrations.com/).

Run the automated tests against a separate PostgreSQL database:

```bash
pytest
```

## API

All routes start with `/api/v1`. Protected routes need `Authorization: Bearer <access_token>`. See [Swagger UI](https://paysplit-api-k4dl.onrender.com/docs) for every endpoint.

| Area | Main paths |
| :--- | :--- |
| Accounts | `/auth`, `/users` |
| Identity | `/kyc` |
| Salary | `/salary-account` |
| Splitting | `/wallets`, `/beneficiaries`, `/split-rules`, `/splits` |
| Reports | `/dashboard`, `/transactions`, `/statements` |
| Admin | `/admin` |
| Webhooks | `/webhooks/payments/{provider}` |

<details>
<summary>Notes for client developers</summary>

- Access tokens last 30 minutes. Refresh tokens last 7 days and work once. Reusing one logs out all of that user's sessions.
- Email and reset codes have 6 digits and are burned after 5 wrong guesses.
- Passwords need 8 to 128 characters, with upper-case, lower-case and a digit.
- `401`: sign in or refresh. `403`: not verified, KYC not approved, or admin only. `429`: wait for `Retry-After`.
- `POST /splits/run-now` needs an `Idempotency-Key` header.
- Money is in kobo. The default currency is NGN and the timezone is `Africa/Lagos`. Only Nigeria is supported.
- `expected_salary_day` is only for reminders. It never triggers a split.

</details>

## Identity checks and limits

1. Add your country and phone number to your profile.
2. Submit a BVN or NIN to `POST /kyc/identity`.
3. Upload a JPEG or PNG selfie (up to 5 MB) to `POST /kyc/liveness`.

The raw BVN or NIN is never stored. Sandbox test values: NIN `70123456789`, BVN `22222222222`. Each user gets 6 attempts before needing support.

| Limit (₦) | Unverified | Tier 1 | Tier 2 |
| :--- | ---: | ---: | ---: |
| Single transfer | 0 | 500,000 | 5,000,000 |
| Daily | 0 | 1,000,000 | 10,000,000 |
| Monthly | 0 | 5,000,000 | 50,000,000 |
| Wallet balance | 0 | 10,000,000 | 100,000,000 |

## Built with

Python 3.12, FastAPI, PostgreSQL, SQLAlchemy 2, Alembic, Pydantic v2, Argon2id, PyJWT, Resend (email), Dojah (KYC), Paystack (payments) and pytest. See [why these tools were chosen](TOOL_CHOICES.md).

Code layout: `app/api/v1` (routes) → `app/services` (business rules) → `app/models` (database). Outside providers sit behind interfaces in `app/ports`, with implementations in `app/adapters`.

## Deploy

[`render.yaml`](render.yaml) sets up the API on Render, with a Neon PostgreSQL database.

1. Create the Neon database. Use a `postgresql+psycopg2://` URL with `?sslmode=require`.
2. Create a Render Blueprint from this repository.
3. Add your environment variables. Render generates `SECRET_KEY` and `KYC_HASH_KEY`.
4. Deploy. Migrations run automatically.
5. Run `python -m app.scripts.seed_admin` once, then check `/health`.

Keep **one worker**, because rate limits and the reconciliation scheduler run inside the process. Behind your own proxy, set `--proxy-headers --forwarded-allow-ips` to the proxy's IP.

## Known limitations

- Registration reveals whether an email already exists.
- Rate limits reset on restart and are not shared between workers.
- The selfie is checked for liveness but not matched to the BVN or NIN photo.
- iPhone HEIC images are not accepted.
- Dojah adapter tests use mocked responses.

### Paystack test account limits

Some test accounts cannot create virtual accounts (`403 feature_unavailable`) or send transfers. The API always tries Paystack first. It simulates the result only if the matching `PAYSTACK_ALLOW_SANDBOX_*_FALLBACK` setting is `true` **and** the key starts with `sk_test_`. This is always disabled with live keys.
