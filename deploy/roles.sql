-- The role the site connects as (ADR-0037). It reads and writes rows and nothing more: it owns
-- no table, so it can neither drop nor empty one, nor switch off a trigger that guards the
-- record of the money. Migrations alone run as the owner, premshop.
--
-- scripts/deploy.py runs this before every migration, on a new volume, an old one and a restored
-- one alike; docs/runbooks/deploy.md, after a change of a password. It repeats without harm.
\set ON_ERROR_STOP on
\getenv owner_password POSTGRES_PASSWORD
\getenv site_password POSTGRES_SITE_PASSWORD
BEGIN;
SELECT 'CREATE ROLE premshop_site'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'premshop_site') \gexec
ALTER ROLE premshop_site
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'site_password';
-- The image sets it once, when it makes the volume.
ALTER ROLE premshop PASSWORD :'owner_password';
-- A grant given by hand, or once written here, ends with this.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM premshop_site;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM premshop_site;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO premshop_site;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO premshop_site;
-- What a migration makes after this is open to the role from the moment it is made.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO premshop_site;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO premshop_site;
COMMIT;
