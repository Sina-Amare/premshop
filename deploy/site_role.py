"""Asks the database, as the site's own role, what that role may do (deploy/roles.sql).

deploy/smoke.sh and deploy/rehearse.sh run it inside web, on databases made for the run: a
statement that is not refused does what it says.
"""

import os

import psycopg

REFUSED = (
    "TRUNCATE payments_refund",
    "ALTER TABLE payments_refund DISABLE TRIGGER ALL",
    "SET session_replication_role = replica",
    "DROP TABLE payments_refund",
    "DROP SCHEMA public CASCADE",
    "CREATE TABLE site_role (id int)",
    "CREATE ROLE site_role",
    "ALTER ROLE premshop_site SUPERUSER",
    "COPY (SELECT 1) TO PROGRAM 'true'",
)
# Whatever migrations made or a restore brought back is the role's to read and write.
CLOSED = """
    SELECT relname FROM pg_class
    WHERE relnamespace = 'public'::regnamespace AND (
        relkind = 'r' AND NOT (
            has_table_privilege(oid, 'SELECT') AND has_table_privilege(oid, 'INSERT')
            AND has_table_privilege(oid, 'UPDATE') AND has_table_privilege(oid, 'DELETE'))
        OR relkind = 'S' AND NOT (
            has_sequence_privilege(oid, 'USAGE') AND has_sequence_privilege(oid, 'SELECT')))
"""

if os.environ.get("POSTGRES_PASSWORD"):
    raise SystemExit("web knows the owner's password")
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as database:
    [(role, tables)] = database.execute(
        "SELECT current_user, (SELECT count(*) FROM pg_tables WHERE schemaname = 'public')"
    )
    if role != "premshop_site" or not tables:
        raise SystemExit(f"web connects as {role} and sees {tables} tables")
    if closed := [name for (name,) in database.execute(CLOSED)]:
        raise SystemExit(f"closed to the site's role: {', '.join(closed)}")
    for statement in REFUSED:
        try:
            database.execute(statement)
        except psycopg.errors.InsufficientPrivilege:
            continue
        raise SystemExit(f"the site's role may {statement}")
