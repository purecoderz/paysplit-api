# PaySplit API

Backend for PaySplit, a salary splitter: incoming salary is routed automatically into savings and transfers to other people by rules the user defines. This repository is the API and engine consumed by separate web and mobile clients.

> **Status:** work in progress. Implemented: authentication, user profile and tier limits, Nigerian KYC (BVN/NIN + liveness via Dojah sandbox), audit log, transactional email. Not yet built: ledger, wallets, beneficiaries, split rules/engine, payments, scheduler, admin API, dashboard, statements. See [docs/04](docs/04-api-endpoints-and-build-roadmap.md) for the roadmap.

## Stack

Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy 2 · Alembic · Pydantic v2 · Argon2id · PyJWT · httpx2 · Resend (email) · Dojah sandbox (KYC) · pytest.
Rationale for each choice: [docs/05 §3](docs/05-api-docs-and-writeup-notes.md).

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in the values
```

Key variables (full table in [docs/05 §2](docs/05-api-docs-and-writeup-notes.md)):

| Variable | Purpose |
| :--- | :--- |
| `DATABASE_URL` / `DATABASE_URL_TEST` | App and test PostgreSQL databases (must differ) |
| `SECRET_KEY`, `KYC_HASH_KEY` | Separate secrets, each at least 32 chars (`openssl rand -hex 32`) |
| `RESEND_API_KEY`, `EMAIL_FROM` | Transactional email |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | Dojah **sandbox** credentials (`DOJAH_BASE_URL` defaults to `https://sandbox.dojah.io`) |

Secrets live only in `.env`, which is git-ignored.

## Run

```bash
alembic upgrade head                      # create tables
python -m app.scripts.seed_admin          # optional: seed an admin (ADMIN_* vars)
uvicorn app.main:app --reload             # development
```

OpenAPI docs: `http://localhost:8000/docs` (spec at `/openapi.json`). Health check: `GET /health`.

### Production

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 \
  --proxy-headers --forwarded-allow-ips="<proxy ip>"
```

- Set `--forwarded-allow-ips` to the proxy's IP. Use `*` only if port 8000 is not reachable from the internet; otherwise clients can spoof their IP.
- Run **one worker**: rate limits are per process.

## Tests

```bash
pytest
```

Tests run against a real PostgreSQL database (`DATABASE_URL_TEST`), not SQLite. Email and KYC providers are replaced with fakes; the Dojah adapter is tested against mocked HTTP responses.

## Architecture

- **Ports and adapters.** Third parties sit behind small interfaces (`app/ports`): `EmailProvider`, `VerificationProvider`. Adapters (`app/adapters`) implement them for Resend and Dojah, and a region router picks the KYC adapter from the user's country. Core services never import a vendor SDK.
- **Layers.** `app/api/v1` (routes, auth/rate-limit dependencies) → `app/services` (business rules) → `app/models` (SQLAlchemy). Schemas in `app/schemas` are the OpenAPI contract.
- **KYC.** BVN or NIN lookup, then a selfie liveness check (multipart upload, JPEG/PNG up to 5 MB). Raw BVN/NIN is never stored, only a masked string and an HMAC hash. Disbursement is gated by `require_kyc_approved`; unverified users are tier 0 with zero limits.
- **Audit log.** Sensitive actions are recorded with PII/secret redaction; security rejections are written on an independent session so rollbacks cannot erase them.
- **Errors.** Validation errors return `{"detail": [{"type", "loc", "msg"}]}` only; `input` and `ctx` are stripped so passwords, IDs and selfies are never echoed.

## Known limitations and trade-offs

- **Registration reveals existing emails.** `POST /auth/register` returns `409` for an existing email (and hashes the password only after that check, so timing differs too). Production would instead email the existing owner and return the same response.
- **Rate limits are per process.** Counters are in memory, reset on restart, and each worker has its own. Production would use Redis. Public auth routes are limited per IP; authenticated KYC routes are limited per user.
- **KYC is passive.** Liveness is a single-image ML check; the selfie is not matched against the BVN/NIN photo and there is no active challenge. KYC is synchronous, so there is no KYC webhook or OTP step.
- **HEIC uploads are rejected** (`415`); mobile clients should send JPEG or PNG.
- **KYC adapter tests use mocked Dojah responses.** Sandbox verification of real response shapes is still to be confirmed (update this line once done).

## Documentation

| File | Contents |
| :--- | :--- |
| [docs/04](docs/04-api-endpoints-and-build-roadmap.md) | Endpoint list and build roadmap |
| [docs/05](docs/05-api-docs-and-writeup-notes.md) | Client contract notes, env vars, deployment, tool-choice writeup |
| [docs/06](docs/06-auth-deep-dive-and-defense.md) | Auth design and defense notes |
