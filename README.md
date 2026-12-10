# Multi-Tenant Cashless Wallet API

A Django REST Framework and PostgreSQL wallet service: multi-tenant
wallets, an immutable append-only ledger, transactional money movement
(deposits, withdrawals, transfers, deposit reversals), database-enforced
idempotency, cursor-paginated history, and reconciliation tooling.

All money operations run through one transactional service boundary
with deterministic row locking, wallet freeze/unfreeze, compensating
deposit reversals, tenant-scoped Idempotency-Key handling, and
`manage.py verify_ledger` reconciliation. The build history (scaffold,
tenant isolation, wallet endpoints, money movement, reconciliation) is
preserved commit by commit.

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
& $py manage.py verify_ledger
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
python manage.py verify_ledger
python manage.py test --verbosity 2
python manage.py create_tenant "Example Org"
```

Expected output: `manage.py verify_ledger` prints
`Ledger verification passed: 0 wallet(s), 0 ledger entries, ... no mismatches.`
on a fresh database and exits 0; any drift is reported to stderr with a
non-zero exit. The full test suite must pass on Python 3.12 with
PostgreSQL 16. Django's test runner creates a separate test database;
the local database user needs permission to create it.
`create_tenant` prints the new tenant's UUID for the `X-Tenant-ID` header.

Start the server with `manage.py runserver` using the virtual
environment's Python. Stop the database with `docker compose stop`.

### Dependencies

The three direct dependencies are pinned. `psycopg[binary]` supplies the PostgreSQL
adapter and its bundled binary implementation for simpler development setup.
Django's built-in test runner avoids an additional test dependency.

## Tenant isolation

Requests identify their tenant through the `X-Tenant-ID` header, resolved
once per request by `TenantResolutionMiddleware` into `request.tenant`.
Every wallet view scopes its queries through `TenantScopedViewMixin`, and
every money service receives the resolved tenant as an argument and
fetches wallets, transactions, and entries strictly inside it - the same
boundary for reads, writes, and history.

- A missing, malformed, or unknown tenant identifier returns `401
  tenant_invalid`, all with the same message: the caller learns nothing
  about which tenants exist.
- A wallet, transaction, or entry belonging to another tenant returns
  `404 not_found`, never `403`: cross-tenant identifiers are
  indistinguishable from nonexistent ones. This covers wallet retrieval,
  deposits, withdrawals, transfers (either side), reversals, freeze
  operations, and history reads.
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
  `active`/`frozen` status, creation timestamp. New wallets start at 0
  pence and `active`; both fields are non-editable, so clients can never
  supply them.
- `WalletTransaction` (table `wallet_transactions`): one row per money
  operation (`deposit`, `withdrawal`, `transfer`, `deposit_reversal`),
  `PROTECT` FK to its tenant, creation timestamp.
- `LedgerEntry` (table `ledger_entries`): the immutable append-only
  financial history. Each row belongs to one wallet and one transaction,
  carries a **signed** integer-pence `amount` (debits negative), the
  wallet's `balance_after` that entry, and, on reversals, a unique
  `reversal_of` reference to the deposit entry being compensated.
  Deposits, withdrawals, and reversals produce one entry; every
  successful transfer produces exactly two linked entries
  (`transfer_out` on the source, `transfer_in` on the destination).
- `IdempotencyRecord` (table `idempotency_records`): one row per
  processed money request: tenant, key, operation, request hash, and
  the exact stored response (status + body) for replay.

The wallet-to-tenant and entry-to-wallet `PROTECT` deletion policies
anticipate an immutable ledger: referenced financial history cannot be
deleted out from under itself, and no deletion endpoints exist. A
PostgreSQL trigger additionally blocks `UPDATE` and `DELETE` on
`ledger_entries` at the database itself.

## Money representation

Money is stored as **integer pence** (`BigIntegerField`), serialized as
exact two-decimal GBP amount strings (`"12.34"`), and computed with
integer arithmetic only. Binary floating point is never used for stored
money or arithmetic.

Why integer pence rather than `DecimalField`/`numeric`: money is a count of
indivisible minor units; integers are exact under addition and subtraction
with no rounding mode or precision-decay questions, and a fixed two-decimal
string at the API boundary avoids float parsing on any client. With a
single currency (GBP only, per the visible assessment requirements — no
currency column), integer pence is the simplest reliable representation.
Postgres `numeric(12,2)` would also be exact, but adds serializer/type
round-trips and client float-parse risk without removing a single failure
mode that integers do not already cover.

### Amount limits

| Limit | Value | Applies to |
| --- | --- | --- |
| Minimum amount | GBP 1.00 | deposit, withdrawal, transfer |
| Maximum single withdrawal | GBP 5,000.00 | withdrawal |
| Maximum single operation | GBP 1,000,000.00 | deposit, transfer (overflow guard; the assessment sets no explicit cap) |
| Maximum wallet balance | GBP 10^12 | any credit target (overflow guard) |

The two guards keep every stored value far below the PostgreSQL
`bigint` ceiling (about 9.2 × 10^18 pence), making integer overflow
structurally unreachable even in the worst case of repeated
maximum-size operations. Request amounts are GBP strings matching
`[0-9]+(\.[0-9]{2})?` — signs, one/three-decimal forms, whitespace,
exponents, and non-ASCII digits are rejected before any arithmetic.

## Database constraints

- `wallet_unique_mobile_per_tenant` — composite UNIQUE on `(tenant, mobile)`:
  the same mobile may exist under different tenants, never twice in one
  tenant. The database arbitrates concurrent duplicate creations (the loser
  is translated into `409 duplicate_mobile` by matching this exact
  constraint name, so no other violation can disguise itself as that error).
- `wallet_balance_nonnegative` — CHECK `balance >= 0`: solvency protected at
  storage.
- `wallet_mobile_uk_format` — CHECK `mobile ~ '^07[0-9]{9}$'`: exactly 11
  ASCII digits starting `07`. The bracket-range `[0-9]` is ASCII-only in
  PostgreSQL, so Unicode digits cannot enter through any code path.
- `wallet_status_domain` — CHECK `status IN ('active','frozen')`.
- `ledger_entry_amount_nonzero` — CHECK `amount <> 0`: no zero-pence
  entries can exist.
- `ledger_entry_balance_nonnegative` — CHECK `balance_after >= 0`: the
  per-entry running balance can never go negative.
- `ledger_entries_reversal_of_id_key` — UNIQUE on `reversal_of` (Postgres
  UNIQUE ignores NULLs): at most one reversal per deposit entry, enforced
  by the database even under concurrent attempts.
- `idempotency_record_unique_tenant_key` — UNIQUE on `(tenant, key)`:
  one request per key per tenant; concurrent duplicates serialize on this
  index and the loser replays the stored response.
- `wallets_ledgerentry_immutable_trigger` — a `BEFORE UPDATE OR DELETE`
  trigger that raises an exception for any attempt to mutate a ledger
  row. Application code only INSERTs; the trigger protects history from
  every other code path (ORM queryset updates, admin actions, raw SQL).
- FK `PROTECT` everywhere: tenants, wallets, transactions, and entries
  cannot be deleted while financial history references them.
- `ledger_entry_wallet_time` index on `(wallet, created_at, id)` serves
  newest-first history pagination.

## API

All endpoints live under `/api/v1/` and require the `X-Tenant-ID` header.
The four money-movement endpoints additionally require an
`Idempotency-Key` header (any string up to 255 characters).

```bash
TENANT="<tenant-uuid>"
BASE="http://127.0.0.1:8000/api/v1"

# Create and retrieve wallets
curl -s "$BASE/wallets/" -H "Content-Type: application/json" \
  -H "X-Tenant-ID: $TENANT" \
  -d '{"owner_name": "Alice", "mobile": "07123456789"}'

curl -s "$BASE/wallets/<wallet_uuid>/" -H "X-Tenant-ID: $TENANT"

# Deposit GBP 10.00
curl -s -X POST "$BASE/wallets/<wallet_uuid>/deposits/" \
  -H "Content-Type: application/json" -H "X-Tenant-ID: $TENANT" \
  -H "Idempotency-Key: order-17" -d '{"amount": "10.00"}'

# Withdraw GBP 10.00 (single withdrawal limit GBP 5,000.00)
curl -s -X POST "$BASE/wallets/<wallet_uuid>/withdrawals/" \
  -H "Content-Type: application/json" -H "X-Tenant-ID: $TENANT" \
  -H "Idempotency-Key: order-18" -d '{"amount": "10.00"}'

# Transfer GBP 10.00 between two wallets of the same tenant
curl -s -X POST "$BASE/transfers/" \
  -H "Content-Type: application/json" -H "X-Tenant-ID: $TENANT" \
  -H "Idempotency-Key: order-19" \
  -d '{"source_wallet_id": "<uuid>", "destination_wallet_id": "<uuid>", "amount": "10.00"}'

# Reverse a deposit with a compensating entry
curl -s -X POST "$BASE/wallets/<wallet_uuid>/reversals/" \
  -H "Content-Type: application/json" -H "X-Tenant-ID: $TENANT" \
  -H "Idempotency-Key: order-20" -d '{"transaction_id": "<deposit-transaction-uuid>"}'

# Freeze / unfreeze (no Idempotency-Key: state transitions, not money)
curl -s -X POST "$BASE/wallets/<wallet_uuid>/freeze/" -H "X-Tenant-ID: $TENANT"
curl -s -X POST "$BASE/wallets/<wallet_uuid>/unfreeze/" -H "X-Tenant-ID: $TENANT"

# Transaction history: 20 entries per page, newest first, cursor-based
curl -s "$BASE/wallets/<wallet_uuid>/transactions/" -H "X-Tenant-ID: $TENANT"
curl -s "$BASE/wallets/<wallet_uuid>/transactions/?cursor=<next_cursor>" \
  -H "X-Tenant-ID: $TENANT"
```

### Response shapes

Deposit/withdrawal `201`:

```json
{
  "id": "9d0c0e5e-...",
  "type": "deposit",
  "amount": "10.00",
  "wallet_id": "3f2504e0-...",
  "wallet_balance": "10.00",
  "status": "completed",
  "created_at": "2026-12-10T12:00:00.000000+00:00"
}
```

Transfer `201` additionally carries `source_wallet_id`,
`destination_wallet_id`, `source_balance`, and `destination_balance`.
Reversal `201` carries `reverses_transaction_id`. `status` is always
`"completed"`: operations are synchronous and final, there are no
pending states. History entries carry signed ledger truth — a
`transfer_out` of GBP 10.00 shows `"amount": "-10.00"` — plus
`balance_after`, `transaction_id`, and `reverses_entry_id` (null except
on reversals). A history page is
`{"results": [...], "next_cursor": "<token>|null"}`.

An idempotent retry (same key, same payload) returns the **byte-identical**
original response and moves no money. Freeze/unfreeze return the wallet
body from `GET /wallets/<uuid>/`.

### Error contract

Every error uses one shape:

```json
{
  "error": {
    "code": "insufficient_funds",
    "message": "Insufficient funds."
  }
}
```

| HTTP | Code | When |
| --- | --- | --- |
| 400 | `validation_failed` | Malformed request body shape |
| 400 | `parse_error` | Malformed JSON body |
| 400 | `invalid_amount` | Amount is not a GBP string like `"10.00"` (numbers, signs, one/three decimals, whitespace, non-ASCII digits) |
| 400 | `invalid_amount` | Amount under GBP 1.00 |
| 400 | `limit_exceeded` | Single withdrawal above GBP 5,000.00 |
| 400 | `amount_too_large` | Single operation above GBP 1,000,000.00 |
| 400 | `wallet_balance_limit_exceeded` | A credit would push the balance above the overflow guard |
| 400 | `insufficient_funds` | Withdrawal, transfer, or reversal exceeds the wallet's balance |
| 400 | `wallet_frozen` | Frozen wallet tries to send funds or reverse a deposit |
| 400 | `same_wallet_transfer` | Transfer source equals destination |
| 400 | `invalid_reversal_target` | Reversal of a non-deposit, or of a deposit held by another wallet |
| 400 | `idempotency_key_missing` | Money request without an Idempotency-Key header |
| 400 | `idempotency_key_invalid` | Idempotency-Key longer than 255 characters |
| 400 | `idempotency_key_conflict` | Key reused with a different payload or operation |
| 400 | `invalid_cursor` | History cursor is malformed or tampered |
| 401 | `tenant_invalid` | Missing, malformed, or unknown `X-Tenant-ID` |
| 404 | `not_found` | Nonexistent/cross-tenant wallet or transaction, or unrouted path |
| 405 | `method_not_allowed` | HTTP method not allowed on the route |
| 409 | `duplicate_mobile` | Mobile already has a wallet in this tenant |
| 409 | `already_reversed` | The deposit has already been reversed |
| 500 | `server_error` | Unhandled server error (no internals leaked) |

The DRF exception handler centralizes formatting; Django-level
`handler404`/`handler405`/`handler500` cover routing failures so even
unmatched paths return the JSON contract. Stack traces, SQL, and
database error text are never exposed.

## Transaction and locking design

Every money operation runs inside one `transaction.atomic()` block:

1. Claim the `IdempotencyRecord` (INSERT) — the unique `(tenant, key)`
   index is the serialization point for duplicate keys.
2. `select_for_update()` every affected wallet **ordered by primary
   key**, so two concurrent transfers touching the same wallet pair lock
   rows in the same order and queue instead of deadlocking.
3. Re-validate status and balance **under those locks** (the assessment
   requirement: validation happens after acquiring locks, so no
   decision is made on stale reads).
4. Append the ledger entries and update the balances.
5. Store the exact response on the idempotency record; commit.

Because the claim, the ledger append, and the balance updates share one
transaction, any failure — validation, injected error, or crash — rolls
everything back: no partial money movement, and a failed request never
consumes its idempotency key. Concurrent duplicates of the same key
serialize on the unique index: the loser's INSERT blocks until the
winner commits, then fails with a constraint violation, and the service
replays the winner's stored response without moving money again. The
same pattern translates the reversal uniqueness violation into a clean
`409 already_reversed`.

`manage.py verify_ledger` recomputes every wallet's balance from its
ledger entries, checks each entry's `balance_after` against the running
total, verifies every transfer has exactly two netting entries, and that
every reversal mirrors its deposit. It reports every mismatch and exits
non-zero on drift; it never repairs data.

## Assumptions

- PostgreSQL 16 only, locally managed or via the bundled Compose file;
  all money-operation tests run against PostgreSQL, never SQLite.
- One Django application (`config` project, `wallets` app), API prefix
  `/api/v1/`; no update/delete endpoints for wallets, transactions, or
  ledger entries exist by design.
- Database credentials and the Django secret key come from the
  environment; the bundled Compose configuration is local development
  only.
- GBP only; no currency column per the visible requirements. Amounts
  cross the API as GBP strings (`"10.00"`, `"10"`) and are parsed to
  integer pence — JSON numbers are rejected because a float is never an
  acceptable money form.
- Minimum amount GBP 1.00 for every operation; maximum single
  withdrawal GBP 5,000.00 (both per the visible assessment).
  Deposits and transfers get a GBP 1,000,000.00 single-operation guard
  and wallets a GBP 10^12 balance guard purely to make integer overflow
  structurally impossible; both are documented here, not stated by the
  assessment.
- **Idempotency semantics:** the `Idempotency-Key` header is required
  for deposit, withdrawal, transfer, and reversal. Keys are scoped per
  tenant, so two tenants may use the same key independently. A key
  reused with a different payload or operation returns `400
  idempotency_key_conflict` (never a replay). Unsuccessful operations
  do not persist their claim, so the same key may be retried safely
  after a failure. Successful responses are stored and replayed
  byte-identically. Keys are retained for the database lifetime (no TTL
  in this scope). Freeze/unfreeze and history reads need no key: they
  are state transitions and reads, not money movements.
- **Frozen wallets cannot send; they can receive.** Withdrawals,
  outgoing transfers, and reversals from a frozen wallet return `400
  wallet_frozen`; deposits and incoming transfers to a frozen wallet
  succeed. Design decision: a reversal is an outflow, so freezing also
  blocks reversals — a wallet owner must not be able to dodge a
  correction by freezing, and "no outflows" stays a single invariant.
- **Reversals:** only deposits, in full, through a new compensating
  entry; the original entry is never mutated (partial reversals,
  withdrawal reversals, and transfer reversals are out of scope).
  Reversing a spent deposit fails with `insufficient_funds` if the
  remaining balance is lower than the deposit — balances never go
  negative. Duplicate reversals (sequential or concurrent) fail with
  `409 already_reversed`; the database UNIQUE on
  `reversal_of` guarantees this even if an application check were
  bypassed.
- **History:** 20 ledger entries per page, newest first, cursor-based;
  ordering is stable because the unique entry id deterministically
  breaks `created_at` ties. Cursors are opaque base64 positions, not
  signed tokens; a tampered cursor yields `400 invalid_cursor` and
  cannot read another wallet's rows because the wallet scope is applied
  before the cursor filter.
- Wallet mobile numbers are UK-only: 11 ASCII digits starting with `07`;
  the same mobile may exist across tenants, never twice in one tenant.
- No login, JWT, API key, session authentication, frontend, Swagger UI,
  multi-currency, background jobs, or extra dependencies.
- Tenants are created by operators through `manage.py create_tenant`;
  there is no tenant registration API.

## AI usage

Milestone 1: ChatGPT assisted with the initial architecture, dependency
research, scaffold, setup documentation, and static review; the scaffold
was then verified at runtime by the candidate.

Milestone 2: an AI agent (Claude) implemented the models, constraints,
tenant middleware, error contract, serializers, views, management
command, tests, and this README, at the candidate's direction.
Verification of every commit ran locally on Python 3.12 with a real
PostgreSQL 16 instance.

Milestone 3: an AI agent (Z.ai GLM) implemented the ledger and
idempotency models, the transactional money services, the money and
history endpoints, the routing error handlers, the `verify_ledger`
command, the concurrency tests, and this README, at the candidate's
direction. Every commit was verified locally (checks, migration drift,
and the full PostgreSQL test suite) before pushing, and CI ran per push.

Genuine AI mistakes caught and fixed during milestone-2 development:

- The first tenant middleware **raised** its 401 exception inside the
  middleware chain; middleware exceptions never reach DRF's exception
  handler and surfaced as 500s. Fixed to return the rendered response.
- The middleware's error helper returned DRF's lazy `Response`; plain
  Django middleware reading `response.content` on the way out raised
  `ContentNotRenderedError`. Fixed to `JsonResponse`.
- The wallet serializer relied on DRF's default `trim_whitespace=True`,
  so `"07123456789 "` (trailing space) passed validation; whitespace
  had to be rejected as sent, not silently repaired. Fixed with
  `trim_whitespace=False`.

Genuine AI mistakes caught and fixed during milestone-3 development:

- The amount regex used Python's `\d`, which matches **any Unicode
  decimal digit**: `"১০.০০"` (Bengali digits) parsed as a valid amount
  because `int()` accepts Unicode digits too. The service's own test
  caught it; the pattern now uses explicit ASCII `[0-9]` ranges, the
  same approach as the mobile validation.
- Assigning the closure-captured `wallet_id` parameter inside the
  deposit/withdrawal/reversal `action()` functions made it a local
  variable and raised `UnboundLocalError` on every call. Fixed by
  normalizing into a distinct local name.
- The money serializers used DRF's `CharField`, which silently coerces
  JSON numbers to strings (`10.5` → `"10.5"`, `10` → `"10"`), blurring
  the "amounts must be strings" contract. Fixed with `StrictAmountField`,
  which rejects non-string input at the serializer boundary.
- Early service test scenarios tried to reverse partially spent
  deposits and misread reversal precondition failures as bugs; the
  rejections were the documented spent-deposit rule working correctly,
  and the tests were corrected (this mistake was in the AI-authored
  tests, not the service).

Genuine AI mistakes caught and fixed during the final pre-submission
audit (all reproduced with regression tests before the fix):

- Idempotency request fingerprints hashed only the operation and body,
  not the target wallet (or transaction) UUIDs from the URL: the same
  key could replay a response against a different wallet, and a replay
  could return a foreign-tenant wallet's stored response before any
  ownership check. Fingerprints now bind the operation, the normalized
  target resource UUIDs, and the canonical payload; target ownership is
  verified before any replay.
- Five error codes drifted from the assessment's required names
  (`amount_below_minimum`, `withdrawal_limit_exceeded`,
  `self_transfer_not_allowed`, `transaction_already_reversed`,
  `idempotency_key_required`); all were replaced with the exact
  required codes. Serializer validation additionally attached a
  `details` field the contract does not allow; removed.
- An oversized digit string (for example thousands of digits) passed
  the amount regex and then crashed Python's `int()` conversion limit,
  producing a 500. Input length is now bounded before conversion.

The candidate must independently author the required edge-case test
(`test_my_edge_case`) and its explanatory comment; it is intentionally
absent from this repository.

## Known gaps

- The required independently written candidate edge-case test
  (`test_my_edge_case`) is not included yet.
- The `X-Tenant-ID` header is an assessment-specific identity mechanism,
  not production authentication. Do not deploy this service publicly
  with real financial data.
- Idempotency records are retained forever (no TTL/expiry), and the
  history cursor is not a signed token.
- Reversals support full-amount deposit reversals only; partial
  reversals, withdrawal, and transfer reversals are out of scope.
- No endpoint lists a tenant's wallets; no wallet update endpoint.
- `verify_ledger` reports but never repairs drift; there is no
  alerting, structured logging, metrics, or rate limiting.
- Concurrency tests use real threads and real row locks but a single
  process; they do not exercise multi-process deployments or
  connection-pooling behavior.
- No load testing, API versioning strategy beyond the `/v1/` prefix,
  or OpenAPI schema.

## Next steps

Before production: replace the tenant header with real per-requester
authentication (OIDC/mTLS), move tenant isolation into PostgreSQL row
level security, add rate limiting and structured audit logging, put an
alert on scheduled `verify_ledger` runs, and load-test the money paths.

Product-wise: partial reversals and reversal of withdrawals/transfers,
statements/exports, wallet listing and admin tooling, idempotency-key
TTL policy, and an event outbox publishing committed transactions for
downstream consumers (notifications, analytics).
