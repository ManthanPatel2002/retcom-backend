# Architecture
- `src/retcom/main.py` — app factory, CORS, mounts routers under `/api`.
- `config.py` — settings from env / `.env` (pydantic-settings).
- `db.py` — SQLAlchemy engine, `SessionDep`. `models.py` — tables. `schemas.py` — API models.
- `api/` — routers: health, instruments, quotes (quotes use `retcom_market` providers).
- `migrations/` — Alembic; `env.py` reads `DATABASE_URL`.
- Docker: `docker-compose.yml` (db, api, web). Test DB `<POSTGRES_DB>_test` made by `docker/initdb-test-db.sh` on first start.
- Money in JSON is a decimal string; datetimes are UTC.
