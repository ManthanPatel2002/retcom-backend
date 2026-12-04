# retcom-backend

FastAPI + PostgreSQL API for Retcom. Uses the sibling `retcom-stock-market` package.
Full run instructions: see the workspace README (one level up) — short version:

```bash
cp .env.example .env            # then set a real POSTGRES_PASSWORD in both places
docker compose up -d db
pip install -e ".[dev]" -e ../stock-market
alembic upgrade head
uvicorn retcom.main:app --reload
```

Endpoints (docs at `/docs`): `GET /api/health`, `GET|POST /api/instruments`, `GET /api/quotes/{symbol}?exchange=NSE|BSE`.
New table → edit `src/retcom/models.py`, then `alembic revision --autogenerate -m "..."` and review the file.
