#!/bin/sh
# Runs once on first DB start: creates the test database next to the main one.
set -e
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "CREATE DATABASE ${POSTGRES_DB}_test;"
