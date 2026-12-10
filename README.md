# Multi-Tenant Wallet API

A Django REST Framework and PostgreSQL wallet service under development.

**Milestone 2:** tenant and wallet models with database constraints,
centralized tenant isolation, wallet creation and retrieval endpoints,
and a PostgreSQL-backed test suite. Money movement (deposits,
withdrawals, transfers, ledger, idempotency) is deliberately not
implemented yet.

## Setup

Prerequisites: Python 3.12, Git, and a running Docker Engine with Docker Compose
v2. A locally managed PostgreSQL database is also acceptable. SQLite is not used.

### Windows (PowerShell)

From the repository root:

```powershell
py -3.12 -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py --version
& $py -m pip install -r requirements.txt
& $py -m pip check

$env:DB_NAME = "wallet_db"
$env:DB_USER = "wallet_user"
$env:DB_HOST = "127.0.0.1"
$env:DB_PORT = "5432"
$localPassword = Read-Host "Local PostgreSQL password" -AsSecureString
$env:DB_PASSWORD = [System.Net.NetworkCredential]::new("", $localPassword).Password
Remove-Variable localPassword
$env:DJANGO_SECRET_KEY = (& $py -c "import secrets; print(secrets.token_urlsafe(48))")
$env:DJANGO_DEBUG = "0"

docker compose up -d --wait
& $py manage.py check
& $py manage.py migrate
& $py manage.py shell -c "from django.db import connection; connection.ensure_connection(); print(connection.vendor); c=connection.cursor(); c.execute('SELECT current_database()'); print(c.fetchone()[0]); c.close()"
& $py manage.py test --verbosity 2
& $py manage.py create_tenant "Example Org"
```

Keep the same database password when reusing the PostgreSQL volume. Use a unique local development password, not any
GitHub or production credential. No activation of the virtual environment is
necessary when invoking its Python directly.

### macOS / Linux (Bash)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python --version
python -m pip install -r requirements.txt
python -m pip check
export DB_NAME=wallet_db DB_USER=wallet_user DB_HOST=127.0.0.1 DB_PORT=5432
read -rsp 'Local PostgreSQL password: ' DB_PASSWORD; echo
export DB_PASSWORD
export DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export DJANGO_DEBUG=0
docker compose up -d --wait
python manage.py check
python manage.py migrate
python manage.py shell -c "from django.db import connection; connection.ensure_connection(); print(connection.vendor); c=connection.cursor(); c.execute('SELECT current_database()'); print(c.fetchone()[0]); c.close()"
python manage.py test --verbosity 2
python manage.py create_tenant "Example Org"
```

Expected database output: `postgresql` and `wallet_db`. The 38-test suite
must pass on Python 3.12 with PostgreSQL. Django's test runner creates a
separate test database; the local database user must have permission to
create it. `create_tenant` prints the new tenant's UUID for use in the
`X-Tenant-ID` header.

Start the server using the virtual environment's Python with
`manage.py runserver`. Stop the local database with `docker compose stop`.
This preserves data. Do not delete the volume to solve a password mismatch
without first checking whether it contains data you need.

### Dependencies

The three direct dependencies are pinned. `psycopg[binary]` supplies the PostgreSQL
adapter and its bundled binary implementation for simpler development setup.
Django's built-in test runner avoids an additional test dependency.

## Tenant isolation

Requests identify their tenant through the `X-Tenant-ID` header, resolved
once per request by `TenantResolutionMiddleware` into `request.tenant`. Every
wallet view scopes its queries to that tenant through
`TenantScopedViewMixin`; future money services reuse the same boundary.

- A missing, malformed, or unknown tenant identifier returns `401
  tenant_invalid`, all with the same message: the caller learns nothing
  about which tenants exist.
- A wallet belonging to another tenant returns `404 not_found`, never `403`:
  cross-tenant identifiers are indistinguishable from nonexistent ones.
- Request bodies can never override tenant ownership: the tenant is
  injected server-side from the resolved header, never deserialized from
  client input.

The header mechanism satisfies the assessment but is **not production
authentication**: the tenant UUID is effectively a shared bearer secret with
no principal, no signature, no expiry, and no revocation. Production would
require per-requester credentials (mTLS, signed tokens, or API keys with
rotation) mapped to tenants server-side. Do not deploy this service publicly
with real financial data.

## Data model

- `Tenant` (table `tenants`): UUID primary key, unique organization name,
  creation timestamp.
- `Wallet` (table `wallets`): UUID primary key, `PROTECT` foreign key to
  `Tenant`, owner name, UK mobile number, integer-pence balance,
  `active`/`frozen` status, creation timestamp.

New wallets start with balance 0 and status `active`; both fields are
non-editable at the model layer and absent from the creation serializer, so
clients cannot supply them.

Ledger and idempotency relationships are designed but deliberately not
modeled in this milestone. The wallet-to-tenant `PROTECT` deletion policy
anticipates an immutable ledger: a tenant that owns wallets (and future
ledger entries) cannot be deleted out from under its financial history. No
deletion endpoints are exposed.

## Money representation

Balances are stored as **integer pence** (`BigIntegerField`), serialized as
exact two-decimal GBP amount strings (`"12.34"`). Binary floating point is
never used for stored money or arithmetic.

Why integer pence rather than `DecimalField`/`numeric`: money is a count of
indivisible minor units; integers are exact under addition and subtraction
with no rounding mode or precision-decay questions, and a fixed two-decimal
string at the API boundary avoids float parsing on any client. With a
single currency (GBP only, per the visible assessment requirements — no
currency column), integer pence is the simplest reliable representation.
Postgres `numeric(12,2)` would also be exact, but adds serializer/type
round-trips and client float-parse risk without removing a single failure
mode that integers do not already cover.

## Database constraints

- `wallet_unique_mobile_per_tenant` — composite UNIQUE on `(tenant, mobile)`:
  the same mobile may exist under different tenants, never twice in one
  tenant. The database arbitrates concurrent duplicate creations (the loser
  is translated into `409 duplicate_mobile`), so the invariant holds even
  under races that serializer checks cannot close.
- `wallet_balance_nonnegative` — CHECK `balance >= 0`: solvency is protected
  at storage, guarding future money operations against application bugs.
- `wallet_mobile_uk_format` — CHECK `mobile ~ '^07[0-9]{9}$'`: exactly 11
  ASCII digits starting `07`. The bracket-range `[0-9]` is ASCII-only in
  PostgreSQL, so Unicode digits (e.g. Bengali numerals `০৭...`) cannot enter
  through any code path that skips validation.
- `wallet_status_domain` — CHECK `status IN ('active','frozen')`: only
  valid wallet states can be stored.
- FK `PROTECT`: tenant rows referenced by wallets cannot be deleted.
- `wallets_tenant_status` index on `(tenant, status)`: supports
  tenant-scoped queries such as future "list active wallets".

One nuance documented by tests: PostgreSQL `varchar` folds a trailing
blank on storage, so `'07123456789 '` is stored as the clean 11-digit
number and the CHECK sees valid data. Whitespace rejection is therefore
enforced at the API layer (`trim_whitespace=False` + full regex match on
the raw value), which rejects unexpected whitespace before it reaches the
database.

## API

Wallet endpoints (send the `X-Tenant-ID` header on every request):

```bash
curl -s http://127.0.0.1:8000/api/v1/wallets/ \
  -H "Content-Type: application/json" \
  -H "X-Tenant-ID: <tenant-uuid>" \
  -d '{"owner_name": "Alice", "mobile": "07123456789"}'
```

Create wallet — `POST /api/v1/wallets/` → `201 Created`:

```json
{
  "id": "3f2504e0-4f89-11d3-9a0c-309c3976ce1c",
  "owner_name": "Alice",
  "mobile": "07123456789",
  "balance": "0.00",
  "status": "active",
  "created_at": "2026-12-10T12:00:00.000000Z"
}
```

Retrieve wallet — `GET /api/v1/wallets/<wallet_uuid>/` → `200 OK` with the
same body. Valid mobile numbers are exactly 11 ASCII digits starting with
`07`. No update, delete, deposit, withdrawal, or transfer endpoints exist in
this milestone.

### Error contract

Every error uses one shape:

```json
{
  "error": {
    "code": "tenant_invalid",
    "message": "A valid tenant ID is required."
  }
}
```

| HTTP | Code | When |
| --- | --- | --- |
| 400 | `validation_failed` | Invalid owner name or mobile (details object included) |
| 400 | `parse_error` | Malformed JSON body |
| 401 | `tenant_invalid` | Missing, malformed, or unknown `X-Tenant-ID` |
| 404 | `not_found` | Nonexistent wallet, or wallet of another tenant |
| 405 | `method_not_allowed` | HTTP method not allowed on the route |
| 409 | `duplicate_mobile` | Mobile already has a wallet in this tenant |
| 500 | `server_error` | Unhandled server error (no internals leaked) |

The exception handler centralizes formatting; stack traces, SQL, and
database error text are never exposed.

## Assumptions

- Use PostgreSQL 16 for local development; all money-operation tests must use
  PostgreSQL, not SQLite.
- Use a single Django application, with a `config` project and `wallets` app.
- Keep the API version prefix at `/api/v1/`.
- Read database credentials and the Django secret key from the environment.
  The bundled Compose configuration is for local development only.
- Follow GBP, a minimum amount of GBP 1 and a single withdrawal limit of
  GBP 5,000 pending any direct clarification from the assessment owner.
- Wallet mobile numbers are UK-only: 11 ASCII digits starting with `07`.
- The same mobile number may be registered under different tenants, but not
  twice within one tenant.
- Money is stored as integer pence (GBP minor units) and serialized as
  two-decimal strings; no currency field per the visible requirements.
- No login, JWT, API key, session authentication, frontend, or background
  jobs.
- Tenants are created by operators through the management command; there is
  no tenant registration API.

## AI usage

Milestone 1: ChatGPT assisted with the initial architecture, dependency
research, scaffold, setup documentation, and static review; the scaffold
was then verified at runtime by the candidate.

Milestone 2: an AI agent (Claude) implemented the models, constraints,
tenant middleware, error contract, serializers, views, management command,
tests, and this README, at the candidate's direction. Verification of every
commit (migrations, checks, the 38-test suite) ran locally on Python 3.12
with a real PostgreSQL 16 instance.

Genuine AI mistakes caught and fixed during milestone-2 development:

- The first tenant middleware **raised** its 401 exception inside the
  middleware chain; middleware exceptions never reach DRF's exception
  handler and surfaced as 500s. Fixed to return the rendered response.
- The middleware's error helper returned DRF's lazy `Response`; plain
  Django middleware reading `response.content` on the way out raised
  `ContentNotRenderedError`. Fixed to `JsonResponse`.
- The wallet serializer relied on DRF's default `trim_whitespace=True`, so
  `"07123456789 "` (trailing space) passed validation; whitespace had to be
  rejected as sent, not silently repaired. Fixed with
  `trim_whitespace=False`.

The candidate must independently author the required edge-case test
(`test_my_edge_case`) and its explanatory comment; it is intentionally
absent from this repository.

## Known gaps

- Money movement (deposits, withdrawals, transfers), the immutable ledger,
  idempotency keys, and their tests are not implemented; only the
  relationships were designed (FK `PROTECT`, balance CHECK).
- The required independently written candidate edge-case test is not
  included.
- The tenant header is an assessment-specific identity mechanism, not
  production authentication. Do not deploy this service publicly with real
  financial data.
- Wallet status transitions (active ↔ frozen) have no endpoint yet.
- No endpoint to list a tenant's wallets (the index exists for it).
- Rate limiting, observability, and structured logging are not present.

## Next steps

Implement the immutable ledger and idempotency models, then money-movement
endpoints (deposit, withdraw, transfer) as transactional operations with
database-enforced invariants, reusing the same tenant-scoped boundary.
Preserve each genuine development commit.
