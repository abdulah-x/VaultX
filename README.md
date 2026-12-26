# VaultX

A crypto portfolio tracker that focuses on analysis, not just balances. Connect a Binance account, and VaultX tracks your holdings with live prices, works out your real profit and loss, and tells you how your portfolio could be better balanced.

> **Status:** work in progress. The backend is feature-complete; the frontend does not yet cover every backend feature.

## What it does

- **Portfolio and P&L**: live value, realized and unrealized profit, invested capital, and true money-weighted return (IRR).
- **Portfolio optimizer**: compares your current allocation with the best risk-adjusted mix (Modern Portfolio Theory).
- **DCA backtester**: simulates recurring buys on real price history against a lump-sum purchase.
- **Trade analytics**: holding times, win rate, and fees with a maker/taker split.
- **Live prices**: Binance WebSocket ticks stored in TimescaleDB and streamed to the browser.
- **AI advisor**: ask questions about your own portfolio in plain language (Google Gemini).
- **Exports**: transaction and tax reports as CSV or PDF.
- **Accounts**: email and password, Google sign-in, and a read-only guest demo.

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
docker compose exec backend python backfill_price_history.py   # about 90 days of prices
docker compose exec backend python create_demo_account.py      # demo user for guest mode
```

Open:

- App: http://localhost:3100
- API docs: http://localhost:8001/docs
- Health check: http://localhost:8001/health

Database migrations run automatically each time the backend starts.

## Configuration

All settings are documented in [`backend/.env.example`](backend/.env.example). Only `SECRET_KEY` is required. These are optional and switch on extra features:

| Setting | Enables |
|---|---|
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | Public market data. Each user connects their own account in the app. |
| `GEMINI_API_KEY` | The AI advisor |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google sign-in |
| `SMTP_*` | Verification and password-reset emails |

`GEMINI_API_KEY`, the Google values and `REDIS_PASSWORD` must also be set in the root `.env`, which Docker Compose reads.

## Project layout

```
backend/    FastAPI app, database migrations, seed scripts
frontend/   Next.js app
docs/       Architecture diagrams
```

## Good to know

- Backtests and the optimizer analyse past data. They are not predictions, and nothing here is financial advice.
- VaultX never places a trade on its own, and it refuses API keys that are allowed to withdraw.
- The Binance testnet has no deposit or withdrawal history, so tax exports there contain trades only.

## License

MIT
