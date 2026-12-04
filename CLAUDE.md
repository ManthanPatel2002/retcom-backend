# Retcom — finance project (Python)

## Stack & commands
- Python 3.12+, venv at `.venv` → `source .venv/bin/activate`
- Install: `pip install -e ".[dev]"`
- Test: `python -m pytest -q`   Lint/format: `ruff check . --fix && ruff format .`

## Layout
- `src/retcom/` — package code
- `tests/` — pytest tests (mirror src structure)
- `data/raw/` — raw input data (git-ignored, never commit)
- `docs/ARCHITECTURE.md` — read only when touching structure
- `docs/DECISIONS.md` — read before changing an established approach
- `NOTES.md` — current task state; read at session start

## Finance rules (mandatory)
- Money: `decimal.Decimal` (or integer minor units). NEVER `float`.
- Rounding: explicit (`ROUND_HALF_UP` unless stated otherwise), only at output boundaries.
- Always carry currency code (ISO 4217) with amounts; never mix currencies silently.
- Datetimes: timezone-aware (`zoneinfo`); store UTC, convert at display.
- Every calculation function gets a unit test incl. edge cases (zero, negative, rounding).
- No real account numbers/PII in code, tests, logs, or commits. Secrets only via `.env`.
