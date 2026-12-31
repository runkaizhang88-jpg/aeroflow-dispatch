-- AeroFlow Dispatch v9.0 — PostgreSQL 16 Non-Superuser NOBYPASSRLS Application Role Bootstrap
-- Ensures FORCE ROW LEVEL SECURITY is strictly enforced at the database engine layer.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'aeroflow_app') THEN
        CREATE ROLE aeroflow_app LOGIN PASSWORD 'change_me_in_production'
            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;

ALTER DATABASE aeroflow OWNER TO aeroflow_app;
GRANT ALL ON SCHEMA public TO aeroflow_app;
ALTER SCHEMA public OWNER TO aeroflow_app;
