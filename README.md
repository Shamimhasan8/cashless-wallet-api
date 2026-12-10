# Multi-Tenant Wallet API

A Django REST Framework and PostgreSQL wallet service under development.

**Milestone 1:** development scaffold only. No wallet endpoints or money
movement functionality are implemented. Do not submit this milestone as a
completed assessment.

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
```

Expected database output: `postgresql` and `wallet_db`. The two smoke tests
should pass on Python 3.12 with PostgreSQL. These are expected, not recorded
results. Django's test runner creates a separate test database; the local database
user must have permission to create it. There are no domain migrations yet.

Start the server using the virtual environment's Python with
`manage.py runserver`. No endpoints are available in this milestone.
Stop the local database with `docker compose stop`. This preserves data.
Do not delete the volume to solve a password mismatch without first checking
whether it contains data you need.

### Dependencies

The three direct dependencies are pinned. `psycopg[binary]` supplies the PostgreSQL
adapter and its bundled binary implementation for simpler development setup.
Django's built-in test runner avoids an additional test dependency. The complete
transitive dependency resolution has not yet been installed or locked.

## Assumptions

- Use PostgreSQL 16 for local development; all money-operation tests must use
  PostgreSQL, not SQLite.
- Use a single Django application, with a `config` project and `wallets` app.
- Keep the API version prefix at `/api/v1/`. No wallet endpoints are exposed
  until tenant isolation is enforced.
- Read database credentials and the Django secret key from the environment.
  The bundled Compose configuration is for local development only.
- Follow GBP, a minimum amount of GBP 1 and a single withdrawal limit of
  GBP 5,000 pending any direct clarification from the assessment owner.
- No login, JWT, API key, session authentication, frontend, or background jobs.

## AI usage

ChatGPT assisted with the initial architecture, dependency research, scaffold,
setup documentation, and static review. The scaffold is AI-assisted and still
requires the candidate's review and runtime verification. An earlier AI-proposed
DRF version could not be independently confirmed during the scaffold review, so
version 3.18.0 was selected from a visible PyPI release record. Installation and
compatibility have not yet been exercised. Candidate-authored work must be
identified separately as development proceeds.

## Known gaps

- Python 3.12, Django, DRF, Psycopg, Docker and PostgreSQL were not available
  together in the scaffold authoring environment. Only static checks have run.
- No tenant, wallet, ledger, idempotency, money operations or domain API tests yet.
- The required independently written candidate edge-case test is not included.
- The tenant header is an assessment-specific identity mechanism, not production
  authentication. Do not deploy this service publicly with real financial data.
- Fresh-clone and remote CI verification have not been completed.

## Next steps

Verify the scaffold on Python 3.12 and PostgreSQL, then introduce tenant and wallet
models, database constraints, centralized tenant scoping, and their tests before
implementing financial operations. Preserve each genuine development commit.
