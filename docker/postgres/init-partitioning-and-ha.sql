-- ==========================================================================
-- AeroFlow Dispatch v10.0 — China National Unified OCC
-- PostgreSQL 16 (and openGauss / KingbaseES PG-Mode) Declarative Monthly
-- Range Partitioning, BRIN Indexing, FORCE RLS & High-Availability Template
--
-- Operational Scale Target:
--   * 15,000+ daily national flights across multi-tenant AOC carriers
--   * High-frequency OCC protocol ingestion (DCS/ATMB/ACARS/ADS-B/BeiDou)
--   * CCAR-121.695 5-year compliance archival via online DETACH PARTITION
--
-- HA / Synchronous Replication Baseline (apply in postgresql.conf / Patroni):
--   wal_level = replica
--   synchronous_commit = on
--   synchronous_standby_names = 'FIRST 1 (occ_standby_1, occ_standby_2)'
--   max_wal_senders = 10
--   max_replication_slots = 10
--   archive_mode = on
-- ==========================================================================

-- --------------------------------------------------------------------------
-- 1. Partitioned Releases Ledger (`releases_partitioned`)
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS releases_partitioned (
    release_id         TEXT NOT NULL,
    airline_id         TEXT NOT NULL DEFAULT 'DEFAULT',
    flight_no          TEXT NOT NULL,
    dep_icao           TEXT NOT NULL,
    dest_icao          TEXT NOT NULL,
    version            INTEGER NOT NULL,
    audit_hash         TEXT NOT NULL,
    decision           TEXT NOT NULL,
    status             TEXT NOT NULL,
    lifecycle_state    TEXT NOT NULL DEFAULT 'PLANNED',
    aircraft_reg       TEXT NOT NULL DEFAULT '',
    reference_utc      TEXT,
    std_utc            TEXT,
    dof_utc            TEXT,
    created_at_utc     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by         TEXT NOT NULL,
    workflow_json      JSONB NOT NULL,
    ofp_json           JSONB NOT NULL,
    provenance_json    JSONB NOT NULL,
    PRIMARY KEY (airline_id, release_id, created_at_utc)
) PARTITION BY RANGE (created_at_utc);

CREATE INDEX IF NOT EXISTS idx_rel_part_created_brin
    ON releases_partitioned USING BRIN (created_at_utc) WITH (pages_per_range = 32);
CREATE INDEX IF NOT EXISTS idx_rel_part_tenant_flight
    ON releases_partitioned (airline_id, flight_no, created_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_rel_part_tenant_decision
    ON releases_partitioned (airline_id, decision, created_at_utc DESC);

ALTER TABLE releases_partitioned ENABLE ROW LEVEL SECURITY;
ALTER TABLE releases_partitioned FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_releases_partitioned ON releases_partitioned;
CREATE POLICY tenant_isolation_releases_partitioned ON releases_partitioned
    USING (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')))
    WITH CHECK (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')));

-- --------------------------------------------------------------------------
-- 2. Partitioned Immutable Audit Event Ledger (`audit_events_partitioned`)
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_events_partitioned (
    event_id           TEXT NOT NULL,
    airline_id         TEXT NOT NULL DEFAULT 'DEFAULT',
    event_type         TEXT NOT NULL,
    actor_id           TEXT NOT NULL,
    actor_role         TEXT NOT NULL,
    resource_id        TEXT NOT NULL,
    summary            TEXT NOT NULL,
    metadata_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at_utc     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (airline_id, event_id, created_at_utc)
) PARTITION BY RANGE (created_at_utc);

CREATE INDEX IF NOT EXISTS idx_audit_part_created_brin
    ON audit_events_partitioned USING BRIN (created_at_utc) WITH (pages_per_range = 32);
CREATE INDEX IF NOT EXISTS idx_audit_part_tenant_type
    ON audit_events_partitioned (airline_id, event_type, created_at_utc DESC);

ALTER TABLE audit_events_partitioned ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_events_partitioned FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_audit_events_partitioned ON audit_events_partitioned;
CREATE POLICY tenant_isolation_audit_events_partitioned ON audit_events_partitioned
    USING (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')))
    WITH CHECK (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')));

-- --------------------------------------------------------------------------
-- 3. Partitioned OCC Protocol Event Bus (`occ_protocol_events_partitioned`)
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS occ_protocol_events_partitioned (
    event_id           TEXT NOT NULL,
    airline_id         TEXT NOT NULL DEFAULT 'DEFAULT',
    protocol           TEXT NOT NULL,
    direction          TEXT NOT NULL DEFAULT 'INBOUND',
    flight_no          TEXT NOT NULL DEFAULT '',
    release_id         TEXT,
    severity           TEXT NOT NULL DEFAULT 'INFO',
    raw_message        TEXT NOT NULL,
    parsed_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    received_at_utc    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (airline_id, event_id, received_at_utc)
) PARTITION BY RANGE (received_at_utc);

CREATE INDEX IF NOT EXISTS idx_occ_proto_part_recv_brin
    ON occ_protocol_events_partitioned USING BRIN (received_at_utc) WITH (pages_per_range = 32);
CREATE INDEX IF NOT EXISTS idx_occ_proto_part_flight
    ON occ_protocol_events_partitioned (airline_id, flight_no, received_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_occ_proto_part_protocol
    ON occ_protocol_events_partitioned (airline_id, protocol, received_at_utc DESC);

ALTER TABLE occ_protocol_events_partitioned ENABLE ROW LEVEL SECURITY;
ALTER TABLE occ_protocol_events_partitioned FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation_occ_protocol_events_partitioned ON occ_protocol_events_partitioned;
CREATE POLICY tenant_isolation_occ_protocol_events_partitioned ON occ_protocol_events_partitioned
    USING (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')))
    WITH CHECK (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')));

-- --------------------------------------------------------------------------
-- 4. Automated Monthly Partition Provisioner & Safety Default Partitions
-- --------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION aeroflow_ensure_monthly_partitions(p_month DATE)
RETURNS VOID
LANGUAGE plpgsql
AS $$
DECLARE
    v_start  TIMESTAMPTZ := date_trunc('month', p_month)::timestamptz;
    v_end    TIMESTAMPTZ := (date_trunc('month', p_month) + INTERVAL '1 month')::timestamptz;
    v_suffix TEXT        := to_char(p_month, 'YYYY_MM');
BEGIN
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS releases_part_%s PARTITION OF releases_partitioned FOR VALUES FROM (%L) TO (%L)',
        v_suffix, v_start, v_end
    );
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS audit_events_part_%s PARTITION OF audit_events_partitioned FOR VALUES FROM (%L) TO (%L)',
        v_suffix, v_start, v_end
    );
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS occ_protocol_events_part_%s PARTITION OF occ_protocol_events_partitioned FOR VALUES FROM (%L) TO (%L)',
        v_suffix, v_start, v_end
    );
END;
$$;

-- Provision rolling monthly partitions (previous month, current month, +6 months ahead)
DO $$
DECLARE
    m_offset INTEGER;
BEGIN
    FOR m_offset IN -1..6 LOOP
        PERFORM aeroflow_ensure_monthly_partitions((date_trunc('month', NOW()) + (m_offset || ' month')::interval)::date);
    END LOOP;
END;
$$;

-- Safety DEFAULT partitions prevent insert failure if cron partition pre-allocation lags
CREATE TABLE IF NOT EXISTS releases_part_default
    PARTITION OF releases_partitioned DEFAULT;
CREATE TABLE IF NOT EXISTS audit_events_part_default
    PARTITION OF audit_events_partitioned DEFAULT;
CREATE TABLE IF NOT EXISTS occ_protocol_events_part_default
    PARTITION OF occ_protocol_events_partitioned DEFAULT;

-- --------------------------------------------------------------------------
-- 5. CCAR-121.695 Cold-Storage Retention Detach Helper (Online / Zero-Lock)
--    Usage after archiving a monthly partition to S3 Object Lock WORM:
--      ALTER TABLE releases_partitioned DETACH PARTITION releases_part_2026_01 CONCURRENTLY;
-- --------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION aeroflow_list_expired_partitions(p_retain_months INTEGER DEFAULT 12)
RETURNS TABLE(parent_table TEXT, partition_name TEXT)
LANGUAGE sql
STABLE
AS $$
    SELECT
        p.relname::text AS parent_table,
        c.relname::text AS partition_name
    FROM pg_inherits i
    JOIN pg_class p ON p.oid = i.inhparent
    JOIN pg_class c ON c.oid = i.inhrelid
    WHERE p.relname IN ('releases_partitioned', 'audit_events_partitioned', 'occ_protocol_events_partitioned')
      AND c.relname ~ '_part_[0-9]{4}_[0-9]{2}$'
      AND to_date(substring(c.relname FROM '([0-9]{4}_[0-9]{2})$'), 'YYYY_MM')
          < (date_trunc('month', NOW()) - (p_retain_months || ' month')::interval)::date
    ORDER BY p.relname, c.relname;
$$;

-- Grant ownership/privileges to non-superuser NOBYPASSRLS application role when present
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aeroflow_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            releases_partitioned,
            audit_events_partitioned,
            occ_protocol_events_partitioned
        TO aeroflow_app;
        GRANT EXECUTE ON FUNCTION aeroflow_ensure_monthly_partitions(DATE) TO aeroflow_app;
        GRANT EXECUTE ON FUNCTION aeroflow_list_expired_partitions(INTEGER) TO aeroflow_app;
    END IF;
END;
$$;
