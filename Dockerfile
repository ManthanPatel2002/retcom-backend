# Build from docker-compose.yml (needs the sibling ../stock-market as build context "stock-market").
# Dependencies come from requirements.lock (pinned + hashed, covers backend and stock-market; regenerate with
#   uv pip compile --universal --python-version 3.12 --generate-hashes pyproject.toml ../stock-market/pyproject.toml -o requirements.lock).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock

COPY --from=stock-market pyproject.toml /deps/stock-market/pyproject.toml
COPY --from=stock-market src /deps/stock-market/src
RUN pip install --no-deps /deps/stock-market

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-deps .

COPY alembic.ini ./
COPY migrations ./migrations

RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app /data
USER app

EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn retcom.main:app --host 0.0.0.0 --port 8000"]
