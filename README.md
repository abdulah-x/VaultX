# VaultX

A crypto portfolio tracker that focuses on analysis, not just balances. Connect a Binance account or enter your trades by hand, and VaultX tracks your holdings with live prices, works out your real profit and loss, and tells you how your portfolio could be better balanced.

> **Status:** work in progress. The backend is feature-complete; the frontend does not yet cover every backend feature.

## What it does

- **Portfolio and P&L**: live value, realized and unrealized profit, invested capital, and true money-weighted return (IRR).
- **Portfolio optimizer**: compares your current allocation with the best risk-adjusted mix (Modern Portfolio Theory).
- **DCA backtester**: simulates recurring buys on real price history against a lump-sum purchase.
- **Your trades, your way**: Binance sync (on demand, or in the background once you switch it on), or manual entry and CSV import with no exchange connected. Deposits and withdrawals count in your cost basis and return.
- **Trade analytics**: holding times, win rate, and fees with a maker/taker split.
- **Live prices**: Binance WebSocket ticks stored in TimescaleDB and streamed to the browser.
- **AI advisor**: ask questions about your own portfolio in plain language (Google Gemini).
- **Exports**: transaction and tax reports as CSV or PDF.
- **Accounts**: email and password, Google sign-in, and a read-only guest demo. You can see and end your sessions, download all your data, and delete your account.

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | Next.js 15, React 19, TypeScript, Tailwind CSS |
| Backend | FastAPI (Python 3.11), SQLAlchemy, Alembic |
| Database | PostgreSQL with TimescaleDB |
| Cache and streaming | Redis |
| Analysis | NumPy, pandas, SciPy |

Architecture diagrams: [frontend](docs/frontend-workflow.png) · [backend requests](docs/backend-request-path.png) · [price pipeline](docs/backend-ingestion-pipeline.png)

## Quick start

You need Docker.

```bash
git clone https://github.com/abdulah-x/VaultX.git
cd VaultX

cp backend/.env.example backend/.env
# Open backend/.env and set SECRET_KEY to a random string of 32+ characters.
# The API will not start without it.

docker compose up -d
```

Then seed some data so the analytics and guest mode have something to show:

```bash
docker compose exec backend python create_demo_account.py      # demo user for guest mode
docker compose exec backend python backfill_price_history.py   # about 90 days of prices
```

Open:

- App: http://localhost:3100
- API docs: http://localhost:8001/docs (set `ENABLE_DOCS=false` to hide them in production)
- Health check: http://localhost:8001/health

Database migrations run automatically each time the backend starts.

## Tests

```bash
bash backend/run_tests.sh
```

Runs the backend test suite in a throwaway container with its own database. Postgres and Redis from `docker compose up -d` must be running. The same tests run on every push through GitHub Actions.

## Configuration

All settings are documented in [`backend/.env.example`](backend/.env.example). Only `SECRET_KEY` is required. These are optional and switch on extra features:

| Setting | Enables |
|---|---|
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | Public market data. Each user connects their own account in the app. |
| `GEMINI_API_KEY` | The AI advisor |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google sign-in |
| `SMTP_*` | Verification and password-reset emails. Without it, new accounts work straight away and are not verified. |
| `ADMIN_EMAILS` | Database backup and restore routes for those accounts |

`GEMINI_API_KEY`, the Google values and `REDIS_PASSWORD` must also be set in the root `.env`, which Docker Compose reads.

## Running it for other people

By default VaultX can only be reached from the computer it runs on. To put it on a server:

1. Set your own `POSTGRES_PASSWORD` and `REDIS_PASSWORD` in the root `.env`, and `CREDENTIAL_ENCRYPTION_KEY` in `backend/.env`.
2. Put a reverse proxy with HTTPS in front, and set `FRONTEND_URL`, `ALLOWED_ORIGINS`, `NEXT_PUBLIC_API_URL` and `FORWARDED_ALLOW_IPS` to match it.
3. Keep `DEBUG=false`, and set `ENABLE_DOCS=false` and `HSTS_ENABLED=true`.

VaultX refuses to start on a public address with the default passwords, with debug mode on, or with every website allowed to call it.

## Project layout

```
backend/    FastAPI app, database migrations, seed scripts
frontend/   Next.js app
docs/       Architecture diagrams
```

## Good to know

- Backtests and the optimizer analyse past data. They are not predictions, and nothing here is financial advice.
- VaultX never places a trade. It only reads your Binance account, refuses API keys that are allowed to withdraw, and warns about keys that can trade. A read-only key is all it needs.
- The Binance testnet has no deposit or withdrawal history, so none is imported there. You can add transfers by hand.

## License

[MIT](LICENSE)
