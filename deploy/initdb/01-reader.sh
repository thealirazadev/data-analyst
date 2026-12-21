#!/bin/sh
# Creates the read-only role the analyst connects as. Runs once, when the volume is new.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v ro_password="$ANALYST_RO_PASSWORD" <<'SQL'
CREATE ROLE analyst_ro LOGIN PASSWORD :'ro_password';
GRANT CONNECT ON DATABASE analytics TO analyst_ro;
SQL
