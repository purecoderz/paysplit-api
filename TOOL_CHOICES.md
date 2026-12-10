# PaySplit API — Tool-Choice Writeup

This document explains the languages, frameworks, libraries, third-party sandboxes, and hosting platforms chosen for the PaySplit backend, along with the engineering trade-offs behind each decision.

---

## Core Architecture Principle: Provider-Agnostic Core

All third-party integrations sit behind narrow port interfaces in `app/ports/` (`VerificationProvider`, `PaymentProvider`, `EmailProvider`), with concrete vendor implementations isolated in `app/adapters/`. Core financial services—the double-entry ledger (`app/services/ledger.py`), split engine (`app/services/split_engine.py`), transfer lifecycle (`app/services/transfers.py`), and reconciliation (`app/services/reconciliation.py`)—never import a vendor SDK or HTTP client directly. Swapping Paystack, Dojah, or Resend requires only a new adapter.

---

## Summary Table

| Layer / Capability | Chosen Tool | Why We Chose It (Trade-offs & Justification) |
| :--- | :--- | :--- |
| **Language & API Framework** | **Python 3.12 + FastAPI** | Native OpenAPI 3.1 schema generation (critical since separate frontend and mobile teams consume the spec as the single source of truth), strict Pydantic v2 validation (`extra="forbid"`), and composable dependency-injection guards (`CurrentUser`, `VerifiedEmailUser`, `KycApprovedUser`, `AdminUser`). |
| **Database, ORM & Migrations** | **PostgreSQL + SQLAlchemy 2 + Alembic** | ACID transactions, row-level locking (`SELECT ... FOR UPDATE`), native `BIGINT` minor-unit (kobo) arithmetic with zero float rounding error, `JSONB` audit details, Postgres `BEFORE UPDATE OR DELETE` immutability triggers, `DEFERRABLE` commit-time balance triggers, and `CHECK` / partial `UNIQUE` constraints that enforce money and KYC invariants even under concurrency. |
| **Hosting & DB Platforms** | **Render (Web Service) + Neon (PostgreSQL)** | Free-tier HTTPS deployment with Blueprint-as-code (`render.yaml`), automatic `alembic upgrade head` via `preDeployCommand`, and managed serverless PostgreSQL on Neon (`sslmode=require`) without manual VPS/TLS maintenance or idle-reclamation risk. Trade-off: Render's free tier spins down after inactivity (cold start on first request) and runs a single instance. |
| **Password Hashing** | **`pwdlib[argon2]` (Argon2id)** | FastAPI's modern, maintained standard replacing unmaintained `passlib`. Argon2id is OWASP's top recommendation—memory-hard against GPU/ASIC cracking and free of `bcrypt`'s 72-byte silent password truncation bug. |
| **JWT Implementation** | **`PyJWT`** | Actively maintained RFC 7519 library replacing unmaintained `python-jose` (and removing unused `ecdsa`/`rsa` attack surface), with strict `sub`, `type`, `iat`, and `exp` validation. |
| **HTTP Client** | **`httpx2`** | Single timeout-enforced HTTP client shared across Starlette/FastAPI `TestClient` and all outbound sandbox adapters (Resend, Dojah, Paystack), avoiding overlapping HTTP libraries (`requests`/`urllib3`). |
| **Transactional Email Sandbox** | **Resend (verified custom domain)** | Free tier (3,000 emails/month) over HTTPS (`443`)—avoiding outbound SMTP port blocks on free cloud hosts—with native `Idempotency-Key` support to prevent duplicate emails and clear separation of retryable (`429`/`5xx`/network) vs. permanent (`4xx`) errors behind `EmailProvider`. |
| **Regional KYC Sandbox (Nigeria)** | **Dojah Sandbox** | Free Nigerian KYC sandbox offering synchronous REST endpoints for **BVN**, **NIN**, and **ML Liveness**. Isolated behind `VerificationProvider` and a country router (`app/adapters/router.py`) so adding other regions requires only a new adapter. |
| **Payments Sandbox (Nigeria)** | **Paystack Sandbox** | Nigerian bank list, account name resolution, Dedicated Virtual Account (DVA) provisioning, HMAC-SHA512 webhooks, and outbound transfers behind `PaymentProvider`. Includes explicit, `sk_test_`-only opt-in fallbacks (`PAYSTACK_ALLOW_SANDBOX_DVA_FALLBACK`, `PAYSTACK_ALLOW_SANDBOX_TRANSFER_FALLBACK`) for Paystack Starter/Test accounts; strictly disabled on `sk_live_` keys. |
| **File Upload Parsing** | **`python-multipart`** | Required by FastAPI for `UploadFile`/`multipart/form-data`. Clients upload KYC selfies natively (avoiding ~33% base64 overhead) while the backend enforces a 5 MB cap and JPEG/PNG magic-byte signature check before calling the provider. |
| **Rate Limiting** | **In-house `SlidingWindowRateLimiter`** | Thread-safe sliding window keyed per client IP (public auth routes) and per `user.id` (authenticated KYC routes) with `Retry-After` headers. Avoids a Redis dependency on a single-worker free-tier host; trade-off: counters live in memory per process and reset on restart (production at scale would move to Redis). |
| **Background Jobs & Scheduling** | **FastAPI `BackgroundTasks` + `APScheduler`** | Free hosting tiers do not include separate background worker dynos or managed Redis. `BackgroundTasks` handles post-commit email dispatch while `APScheduler` inside FastAPI `lifespan` runs periodic transfer reconciliation and retries using PostgreSQL row locks (`SELECT ... FOR UPDATE SKIP LOCKED`) to prevent duplicate execution. |
| **PDF Receipts & Statements** | **Pure-Python PDF 1.4 (`app/services/pdf.py`)** | Zero system/C library dependencies (avoids WeasyPrint/Cairo build failures on free cloud hosts) while generating valid, ledger-reconciled PDF receipts and statements with escaped ASCII `NGN` formatting. |
| **Automated Testing** | **`pytest` + Real PostgreSQL (`DATABASE_URL_TEST`)** | Exercises real PostgreSQL `CHECK` constraints, partial `UNIQUE` indexes, immutability triggers, `SELECT ... FOR UPDATE` concurrency locks, and transaction rollbacks rather than hiding bugs behind SQLite or mocks. |

---

## Key Operational & Security Trade-Offs (v1)

- **Single Uvicorn Worker (`--workers 1`):** Keeps in-memory rate-limit counters and the in-process `APScheduler` reconciliation loop consistent and fits Argon2id's memory footprint on free-tier hosts. Horizontal scaling in production would move rate limiting to Redis and reconciliation to a dedicated worker.
- **Reverse Proxy Trust (`--proxy-headers --forwarded-allow-ips`):** `get_client_ip()` never reads raw `X-Forwarded-For` directly in Python to prevent IP spoofing; instead, Uvicorn trusts only the host reverse proxy.
- **Passive KYC Liveness:** Uses Dojah's single-image ML liveness check without face-matching against the BVN/NIN photo or active challenge (blink/turn). Acceptable for sandbox scope; live production would add face-match and active liveness.
- **Registration `409` Trade-Off:** `POST /api/v1/auth/register` returns `409 Conflict` for an existing email for clear client UX during testing; all other public auth endpoints (`login`, `resend-verification`, `forgot-password`) are non-enumerating.
