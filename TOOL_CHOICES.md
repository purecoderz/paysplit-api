# Why We Chose These Tools

## The main idea

The money logic does not depend on any outside company. Paystack, Dojah and Resend each sit behind a small interface (in `app/ports`), with their code in `app/adapters`. To replace one, write a new adapter.

## Core

| Tool | Why |
| :--- | :--- |
| **Python 3.12 + FastAPI** | Generates API docs automatically for the web and mobile teams, and rejects invalid requests. |
| **PostgreSQL** | Transactions, row locks and database rules that protect money, even when requests arrive together. |
| **SQLAlchemy 2 + Alembic** | Database access and versioned schema changes. |

## Security

| Tool | Why |
| :--- | :--- |
| **Argon2id** (`pwdlib`) | Makes password cracking expensive. Has no 72-byte limit, unlike bcrypt. |
| **PyJWT** | A maintained library for login tokens, replacing `python-jose`. |
| **Own rate limiter** | Limits repeated requests without needing Redis. |

## Outside services

| Tool | Why |
| :--- | :--- |
| **Paystack** (sandbox) | Bank list, account name checks, virtual accounts, signed webhooks and transfers. |
| **Dojah** (sandbox) | Free BVN, NIN and selfie liveness checks. |
| **Resend** | Free email over HTTPS, which avoids blocked SMTP ports. Prevents duplicate sends. |

## Hosting and supporting tools

| Tool | Why |
| :--- | :--- |
| **Render + Neon** | Free hosting and managed PostgreSQL, with migrations run on each deploy. |
| **BackgroundTasks + APScheduler** | Sends emails and retries transfers without a separate worker server. |
| **httpx2** | One HTTP client, with timeouts, for tests and outside calls. |
| **python-multipart** | Handles selfie uploads. |
| **Own PDF generator** | Creates receipts and statements without system libraries that can fail to install. |
| **pytest + real PostgreSQL** | Tests the real database rules and locks, which SQLite or mocks would miss. |

## Trade-offs

| What we did | The cost | Later improvement |
| :--- | :--- | :--- |
| One server process | Limited capacity | Redis and a separate worker |
| Rate limits kept in memory | Reset on restart | Store them in Redis |
| Free Render plan | Slow first request after idle time | Paid plan |
| Single-image liveness check | Selfie is not matched to the BVN/NIN photo | Face match and active liveness |
| Registration says if an email exists | Others can discover accounts | Return the same response for everyone |

**Proxy note:** the app does not read `X-Forwarded-For` itself, because it can be faked. Uvicorn is told which proxy to trust.

**Paystack test accounts:** optional fallbacks simulate virtual accounts and transfers. They work only with `sk_test_` keys.
