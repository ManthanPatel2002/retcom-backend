# Build from docker-compose.yml (needs the sibling ../stock-market as build context "stock-market").
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY --from=stock-market pyproject.toml /deps/stock-market/pyproject.toml
COPY --from=stock-market src /deps/stock-market/src
RUN pip install /deps/stock-market

COPY pyproject.toml ./
COPY src ./src
RUN pip install .

COPY alembic.ini ./
COPY migrations ./migrations

RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn retcom.main:app --host 0.0.0.0 --port 8000"]
