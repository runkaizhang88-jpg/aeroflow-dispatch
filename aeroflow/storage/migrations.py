"""
Dual-Dialect Versioned Forward Schema Migration Runner (SQLite & PostgreSQL) (v4.0).

Provides Alembic-style tracked migrations (`schema_migrations` table) ensuring safe,
idempotent upgrades across v1/v2/v3/v4 databases without manual table drops.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, List, Tuple

from aeroflow.storage.backend import is_pg_wire_compatible


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _col_exists(conn: Any, table: str, column: str) -> bool:
    dialect = getattr(conn, "dialect", "sqlite")
    if is_pg_wire_compatible(dialect):
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
            (table, column),
        ).fetchone()
        return row is not None
    if dialect == "dm8":
        row = conn.execute(
            "SELECT 1 FROM user_tab_columns WHERE UPPER(table_name) = UPPER(?) AND UPPER(column_name) = UPPER(?)",
            (table, column),
        ).fetchone()
        return row is not None
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == column for r in rows)


def _m001_initial(conn: Any) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS releases (
            release_id TEXT PRIMARY KEY,
            flight_no TEXT NOT NULL,
            dep_icao TEXT NOT NULL,
            dest_icao TEXT NOT NULL,
            version INTEGER NOT NULL,
            audit_hash TEXT NOT NULL,
            decision TEXT NOT NULL,
            status TEXT NOT NULL,
            reference_utc TEXT,
            created_at_utc TEXT NOT NULL,
            created_by TEXT NOT NULL,
            workflow_json TEXT NOT NULL,
            ofp_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_releases_flight ON releases(flight_no, version DESC);
        CREATE INDEX IF NOT EXISTS idx_releases_created ON releases(created_at_utc DESC);

        CREATE TABLE IF NOT EXISTS signoffs (
            signoff_id TEXT PRIMARY KEY,
            release_id TEXT NOT NULL REFERENCES releases(release_id) ON DELETE CASCADE,
            audit_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('DISPATCHER', 'CAPTAIN')),
            signer_id TEXT NOT NULL,
            signer_name TEXT NOT NULL,
            license_no TEXT NOT NULL,
            signature_sha256 TEXT NOT NULL,
            remarks TEXT NOT NULL DEFAULT '',
            signed_at_utc TEXT NOT NULL,
            UNIQUE(release_id, role)
        );

        CREATE TABLE IF NOT EXISTS dataset_snapshots (
            dataset_name TEXT PRIMARY KEY,
            dataset_version TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            synced_at_utc TEXT NOT NULL,
            meta_json TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            actor_role TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            summary TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at_utc DESC);
        """
    )


def _m002_pki_overrides_and_tenants(conn: Any) -> None:
    if not _col_exists(conn, "releases", "airline_id"):
        conn.execute("ALTER TABLE releases ADD COLUMN airline_id TEXT NOT NULL DEFAULT 'DEFAULT'")
    if not _col_exists(conn, "releases", "valid_until_utc"):
        conn.execute("ALTER TABLE releases ADD COLUMN valid_until_utc TEXT")
    if not _col_exists(conn, "releases", "code_manifest_json"):
        conn.execute("ALTER TABLE releases ADD COLUMN code_manifest_json TEXT NOT NULL DEFAULT '{}'")

    if not _col_exists(conn, "signoffs", "signature_ed25519_b64"):
        conn.execute("ALTER TABLE signoffs ADD COLUMN signature_ed25519_b64 TEXT NOT NULL DEFAULT ''")
    if not _col_exists(conn, "signoffs", "public_key_pem"):
        conn.execute("ALTER TABLE signoffs ADD COLUMN public_key_pem TEXT NOT NULL DEFAULT ''")
    if not _col_exists(conn, "signoffs", "key_fingerprint"):
        conn.execute("ALTER TABLE signoffs ADD COLUMN key_fingerprint TEXT NOT NULL DEFAULT ''")
    if not _col_exists(conn, "signoffs", "tsa_token_sha256"):
        conn.execute("ALTER TABLE signoffs ADD COLUMN tsa_token_sha256 TEXT NOT NULL DEFAULT ''")
    if not _col_exists(conn, "signoffs", "canonical_payload"):
        conn.execute("ALTER TABLE signoffs ADD COLUMN canonical_payload TEXT NOT NULL DEFAULT ''")

    if not _col_exists(conn, "audit_events", "airline_id"):
        conn.execute("ALTER TABLE audit_events ADD COLUMN airline_id TEXT NOT NULL DEFAULT 'DEFAULT'")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS release_overrides (
            override_id TEXT PRIMARY KEY,
            release_id TEXT NOT NULL REFERENCES releases(release_id) ON DELETE CASCADE,
            check_code TEXT NOT NULL,
            approver_id TEXT NOT NULL,
            approver_name TEXT NOT NULL,
            approver_role TEXT NOT NULL,
            license_no TEXT NOT NULL,
            justification TEXT NOT NULL,
            signature_ed25519_b64 TEXT NOT NULL,
            public_key_pem TEXT NOT NULL,
            key_fingerprint TEXT NOT NULL,
            tsa_token_sha256 TEXT NOT NULL,
            canonical_payload TEXT NOT NULL,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_overrides_release ON release_overrides(release_id);
        """
    )


def _m003_flight_following_and_revocations(conn: Any) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS flight_following_reports (
            report_id TEXT PRIMARY KEY,
            release_id TEXT NOT NULL REFERENCES releases(release_id) ON DELETE CASCADE,
            reported_at_utc TEXT NOT NULL,
            reporter_id TEXT NOT NULL,
            fix_ident TEXT NOT NULL,
            actual_fl INTEGER NOT NULL,
            actual_efob_kg INTEGER NOT NULL,
            planned_efob_kg INTEGER NOT NULL,
            fuel_delta_kg INTEGER NOT NULL,
            eta_delta_min INTEGER NOT NULL DEFAULT 0,
            redispatch_decision TEXT NOT NULL,
            status_flag TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_ff_release ON flight_following_reports(release_id, reported_at_utc DESC);

        CREATE TABLE IF NOT EXISTS revoked_tokens (
            jti TEXT PRIMARY KEY,
            revoked_at_utc TEXT NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_revoked_exp ON revoked_tokens(expires_at);
        """
    )


def _m004_x509_occ_and_amendments(conn: Any) -> None:
    # X.509 certificate chain & RFC 3161 TSA columns on signoffs & overrides
    for tbl in ("signoffs", "release_overrides"):
        if not _col_exists(conn, tbl, "signer_cert_pem"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN signer_cert_pem TEXT NOT NULL DEFAULT ''")
        if not _col_exists(conn, tbl, "cert_serial_hex"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN cert_serial_hex TEXT NOT NULL DEFAULT ''")
        if not _col_exists(conn, tbl, "rfc3161_token_b64"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN rfc3161_token_b64 TEXT NOT NULL DEFAULT ''")
        if not _col_exists(conn, tbl, "tsa_mode"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN tsa_mode TEXT NOT NULL DEFAULT 'INTERNAL_X509_TSA'")
        if not _col_exists(conn, tbl, "attestation_level"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN attestation_level TEXT NOT NULL DEFAULT 'SOFTWARE_X509_CA_DEV'")

    # Amended Release lineage & operational flight lifecycle columns on releases
    if not _col_exists(conn, "releases", "parent_release_id"):
        conn.execute("ALTER TABLE releases ADD COLUMN parent_release_id TEXT")
    if not _col_exists(conn, "releases", "amendment_seq"):
        conn.execute("ALTER TABLE releases ADD COLUMN amendment_seq INTEGER NOT NULL DEFAULT 0")
    if not _col_exists(conn, "releases", "lifecycle_state"):
        conn.execute("ALTER TABLE releases ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'PLANNED'")
    if not _col_exists(conn, "releases", "aircraft_reg"):
        conn.execute("ALTER TABLE releases ADD COLUMN aircraft_reg TEXT NOT NULL DEFAULT ''")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS occ_work_orders (
            wo_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            aircraft_reg TEXT NOT NULL,
            mel_code TEXT NOT NULL,
            item_type TEXT NOT NULL DEFAULT 'MEL',
            category TEXT NOT NULL DEFAULT 'C',
            status TEXT NOT NULL DEFAULT 'OPEN',
            opened_at_utc TEXT NOT NULL,
            due_at_utc TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_wo_tail ON occ_work_orders(airline_id, aircraft_reg, status);

        CREATE TABLE IF NOT EXISTS occ_events (
            event_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            release_id TEXT,
            source_system TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            processed_result_json TEXT NOT NULL,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_occ_events_rel ON occ_events(release_id, created_at_utc DESC);
        """
    )


def _m005_rls_and_tenant_snapshots(conn: Any) -> None:
    if not _col_exists(conn, "dataset_snapshots", "airline_id"):
        conn.execute("ALTER TABLE dataset_snapshots ADD COLUMN airline_id TEXT NOT NULL DEFAULT 'DEFAULT'")
    dialect = getattr(conn, "dialect", "sqlite")
    if dialect == "postgresql":
        # Note: dataset_snapshots is platform-wide shared aeronautical reference data (NOT tenant-RLS locked).
        for tbl in ("releases", "audit_events", "occ_work_orders", "occ_events"):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            conn.execute(
                f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                f"USING (airline_id = COALESCE(NULLIF(current_setting('app.airline_id', true), ''), airline_id))"
            )


def _m006_v7_persistent_opsspecs_aftn_efb(conn: Any) -> None:
    dialect = getattr(conn, "dialect", "sqlite")
    id_col = (
        "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
        if dialect == "postgresql"
        else "INTEGER PRIMARY KEY AUTOINCREMENT"
    )
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS opsspecs_rules (
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            level TEXT NOT NULL,
            rule_key TEXT NOT NULL,
            rules_json TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            updated_by TEXT NOT NULL DEFAULT 'system',
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (airline_id, level, rule_key)
        );

        CREATE TABLE IF NOT EXISTS opsspecs_history (
            id {id_col},
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            version INTEGER NOT NULL,
            level TEXT NOT NULL,
            rule_key TEXT NOT NULL,
            rules_json TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            ts_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS aftn_filings (
            filing_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            release_id TEXT,
            flight_no TEXT NOT NULL,
            dep_icao TEXT NOT NULL,
            dest_icao TEXT NOT NULL,
            eobt_utc TEXT NOT NULL,
            state TEXT NOT NULL,
            ctot_utc TEXT,
            fpl_text TEXT NOT NULL DEFAULT '',
            history_json TEXT NOT NULL DEFAULT '[]',
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_aftn_tenant ON aftn_filings(airline_id, updated_at_utc DESC);

        CREATE TABLE IF NOT EXISTS efb_packages (
            package_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            release_id TEXT NOT NULL,
            flight_no TEXT NOT NULL,
            audit_hash TEXT NOT NULL,
            decision TEXT NOT NULL,
            block_fuel_kg REAL,
            measured_fob_kg REAL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            dispatched_by TEXT NOT NULL,
            pilot_id TEXT,
            created_at_utc TEXT NOT NULL,
            acked_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_efb_rel ON efb_packages(airline_id, release_id, created_at_utc DESC);
        """
    )
    if dialect == "postgresql":
        for tbl in (
            "releases",
            "audit_events",
            "occ_work_orders",
            "occ_events",
            "opsspecs_rules",
            "opsspecs_history",
            "aftn_filings",
            "efb_packages",
        ):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
            conn.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            conn.execute(
                f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                f"USING (airline_id = current_setting('app.airline_id', true)) "
                f"WITH CHECK (airline_id = current_setting('app.airline_id', true))"
            )


def _m007_v8_child_rls_lmc_worm_airac_cms(conn: Any) -> None:
    """
    v8.0 enterprise persistence & RLS completeness:
    - Adds `airline_id` + `ltv_bundle_json` to child tables (`signoffs`, `release_overrides`, `flight_following_reports`)
    - Ensures `dataset_snapshots` is NOT locked by tenant RLS (shared platform aeronautical data)
    - Adds immutable `lmc_amendments` (never mutates signed `releases.ofp_json` in place)
    - Adds DB-backed `worm_chain_ledger`, `airac_cycles`, and `cms_crew_rosters`
    """
    for tbl in ("signoffs", "release_overrides", "flight_following_reports"):
        if not _col_exists(conn, tbl, "airline_id"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN airline_id TEXT NOT NULL DEFAULT 'DEFAULT'")
    for tbl in ("signoffs", "release_overrides"):
        if not _col_exists(conn, tbl, "ltv_bundle_json"):
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN ltv_bundle_json TEXT NOT NULL DEFAULT '{{}}'")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS lmc_amendments (
            lmc_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            release_id TEXT NOT NULL REFERENCES releases(release_id) ON DELETE CASCADE,
            pax_delta INTEGER NOT NULL DEFAULT 0,
            cargo_delta_kg REAL NOT NULL DEFAULT 0,
            zfw_delta_kg REAL NOT NULL DEFAULT 0,
            new_zfw_kg REAL NOT NULL,
            new_tow_kg REAL NOT NULL,
            threshold_kg REAL NOT NULL,
            actor_id TEXT NOT NULL,
            pic_reack_required INTEGER NOT NULL DEFAULT 1,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_lmc_rel ON lmc_amendments(airline_id, release_id, created_at_utc DESC);

        CREATE TABLE IF NOT EXISTS worm_chain_ledger (
            seq INTEGER NOT NULL,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            release_id TEXT NOT NULL,
            prev_release_sha256 TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            envelope_sha256 TEXT NOT NULL,
            storage_mode TEXT NOT NULL,
            worm_path TEXT NOT NULL,
            retain_until_utc TEXT NOT NULL,
            sealed_at_utc TEXT NOT NULL,
            PRIMARY KEY (airline_id, seq)
        );
        CREATE INDEX IF NOT EXISTS idx_worm_rel ON worm_chain_ledger(airline_id, release_id);

        CREATE TABLE IF NOT EXISTS airac_cycles (
            cycle_id TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('STAGED', 'ACTIVE', 'ARCHIVED')),
            effective_from_utc TEXT NOT NULL,
            effective_until_utc TEXT NOT NULL,
            crc32_hex TEXT NOT NULL,
            sha256_hex TEXT NOT NULL,
            record_count INTEGER NOT NULL DEFAULT 0,
            provider TEXT NOT NULL DEFAULT 'arinc424_132',
            payload_json TEXT NOT NULL,
            staged_at_utc TEXT NOT NULL,
            activated_at_utc TEXT
        );

        CREATE TABLE IF NOT EXISTS cms_crew_rosters (
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            flight_no TEXT NOT NULL,
            roster_json TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT 'cms',
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (airline_id, flight_no)
        );
        """
    )

    dialect = getattr(conn, "dialect", "sqlite")
    if dialect == "postgresql":
        # Shared platform aeronautical reference snapshots remain readable across all tenants
        conn.execute("ALTER TABLE dataset_snapshots NO FORCE ROW LEVEL SECURITY")
        conn.execute("ALTER TABLE dataset_snapshots DISABLE ROW LEVEL SECURITY")
        conn.execute("DROP POLICY IF EXISTS tenant_isolation_dataset_snapshots ON dataset_snapshots")

        for tbl in (
            "signoffs",
            "release_overrides",
            "flight_following_reports",
            "lmc_amendments",
            "worm_chain_ledger",
            "cms_crew_rosters",
        ):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
            conn.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            conn.execute(
                f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                f"USING (airline_id = current_setting('app.airline_id', true)) "
                f"WITH CHECK (airline_id = current_setting('app.airline_id', true))"
            )


def _m008_v9_child_rls_backfill_and_flight_legs(conn: Any) -> None:
    """
    v9.0 domain & RLS hardening migration:
    - Backfills historical child-table `airline_id` from parent `releases.airline_id` so multi-tenant rows never leak to DEFAULT.
    - Adds first-class `flight_legs` table (`dof_utc`, `std_utc`, `etd_utc`, `ctot_utc`, `tail_reg`, `ops_state`) and `notam_state` table.
    - Adds indexed operational columns (`std_utc`, `dof_utc`, `dep_rwy`, `dest_rwy`, `altn1_icao`, `altn2_icao`, `to_altn_icao`, `dest1_icao`, `etops_altns_json`, `row_version`) to `releases`.
    - Adds `(airline_id, ...)` tenant-leading composite indexes for PostgreSQL query performance.
    """
    dialect = getattr(conn, "dialect", "sqlite")

    # 1. Backfill child-table airline_id from parent releases safely (temporarily suspending FORCE RLS on PG as table owner)
    if dialect == "postgresql":
        for tbl in ("releases", "signoffs", "release_overrides", "flight_following_reports"):
            conn.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY")
        for child in ("signoffs", "release_overrides", "flight_following_reports"):
            conn.execute(
                f"UPDATE {child} AS c SET airline_id = r.airline_id "
                f"FROM releases AS r WHERE c.release_id = r.release_id AND c.airline_id <> r.airline_id"
            )
        for tbl in ("releases", "signoffs", "release_overrides", "flight_following_reports"):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
    else:
        for child in ("signoffs", "release_overrides", "flight_following_reports"):
            conn.execute(
                f"UPDATE {child} SET airline_id = ("
                f"SELECT r.airline_id FROM releases r WHERE r.release_id = {child}.release_id"
                f") WHERE EXISTS (SELECT 1 FROM releases r WHERE r.release_id = {child}.release_id AND r.airline_id <> {child}.airline_id)"
            )

    # 2. Add operational first-class columns to releases (eliminates parsing 200 full OFP JSONs for blast radius & timeline)
    new_rel_cols = [
        ("std_utc", "TEXT"),
        ("dof_utc", "TEXT"),
        ("dep_rwy", "TEXT NOT NULL DEFAULT ''"),
        ("dest_rwy", "TEXT NOT NULL DEFAULT ''"),
        ("altn1_icao", "TEXT NOT NULL DEFAULT ''"),
        ("altn2_icao", "TEXT NOT NULL DEFAULT ''"),
        ("to_altn_icao", "TEXT NOT NULL DEFAULT ''"),
        ("dest1_icao", "TEXT NOT NULL DEFAULT ''"),
        ("etops_altns_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("row_version", "INTEGER NOT NULL DEFAULT 1"),
    ]
    for col, col_def in new_rel_cols:
        if not _col_exists(conn, "releases", col):
            conn.execute(f"ALTER TABLE releases ADD COLUMN {col} {col_def}")

    # 3. First-class flight_legs & notam_state tables + tenant-leading composite indexes
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS flight_legs (
            flight_leg_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            flight_no TEXT NOT NULL,
            dof_utc TEXT NOT NULL,
            std_utc TEXT NOT NULL,
            etd_utc TEXT,
            ctot_utc TEXT,
            dep_icao TEXT NOT NULL,
            dest_icao TEXT NOT NULL,
            tail_reg TEXT NOT NULL DEFAULT '',
            ops_state TEXT NOT NULL DEFAULT 'PLANNED',
            updated_at_utc TEXT NOT NULL,
            UNIQUE(airline_id, flight_no, dof_utc)
        );
        CREATE INDEX IF NOT EXISTS idx_flight_legs_tenant_std ON flight_legs(airline_id, std_utc DESC);

        CREATE TABLE IF NOT EXISTS notam_state (
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            notam_id TEXT NOT NULL,
            icao TEXT NOT NULL,
            series_type TEXT NOT NULL DEFAULT 'NOTAMN',
            replaces_id TEXT,
            state TEXT NOT NULL DEFAULT 'ACTIVE',
            raw_text TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (airline_id, notam_id)
        );
        CREATE INDEX IF NOT EXISTS idx_notam_state_icao ON notam_state(airline_id, icao, state);

        CREATE INDEX IF NOT EXISTS idx_releases_tenant_created ON releases(airline_id, created_at_utc DESC, version DESC);
        CREATE INDEX IF NOT EXISTS idx_releases_tenant_flight_dof ON releases(airline_id, flight_no, dof_utc);
        CREATE INDEX IF NOT EXISTS idx_signoffs_tenant_rel ON signoffs(airline_id, release_id, signed_at_utc ASC);
        CREATE INDEX IF NOT EXISTS idx_overrides_tenant_rel ON release_overrides(airline_id, release_id, created_at_utc ASC);
        """
    )

    if dialect == "postgresql":
        for tbl in ("flight_legs", "notam_state"):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
            conn.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            conn.execute(
                f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                f"USING (airline_id = current_setting('app.airline_id', true)) "
                f"WITH CHECK (airline_id = current_setting('app.airline_id', true))"
            )


def _m009_v10_china_occ_governance_bus_and_partitioning(conn: Any) -> None:
    """
    v10.0 China National Unified OCC two-tier governance & protocol bus migration:
    - Adds `airline_tenants` (carrier registry with CAAC bureau, high-plateau & ETOPS approvals, crypto suite, WORM retention)
    - Adds `dispatcher_seats` (seat-sector staffing, CCAR-121.465 duty hours, active flight list; tenant-RLS isolated)
    - Adds `occ_protocol_events` (DCS LDM/CPM/LMC, ATMB FPL/SAM-CTOT/DLA, ACARS OOOI/POS, ADS-B, BeiDou event bus; tenant-RLS isolated)
    - Adds `caac_regulatory_inspections` (immutable regulator audit ledger; platform/regulator readable)
    - Enables AND FORCES PostgreSQL Row-Level Security on `dispatcher_seats` and `occ_protocol_events`
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS airline_tenants (
            airline_id TEXT PRIMARY KEY,
            icao_code TEXT NOT NULL,
            name TEXT NOT NULL,
            name_zh TEXT NOT NULL DEFAULT '',
            aoc_cert_no TEXT NOT NULL DEFAULT '',
            caac_bureau TEXT NOT NULL DEFAULT 'NORTH',
            high_plateau_approved INTEGER NOT NULL DEFAULT 0,
            etops_max_min INTEGER NOT NULL DEFAULT 120,
            crypto_suite TEXT NOT NULL DEFAULT 'DUAL',
            worm_retention_years INTEGER NOT NULL DEFAULT 5,
            active INTEGER NOT NULL DEFAULT 1,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS dispatcher_seats (
            seat_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            seat_name TEXT NOT NULL,
            sector_scope TEXT NOT NULL DEFAULT 'DOMESTIC_TRUNK',
            dispatcher_id TEXT NOT NULL DEFAULT '',
            dispatcher_name TEXT NOT NULL DEFAULT '',
            license_no TEXT NOT NULL DEFAULT '',
            shift_start_utc TEXT,
            duty_hours REAL NOT NULL DEFAULT 0.0,
            active_flights_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'ON_DUTY',
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS occ_protocol_events (
            event_id TEXT PRIMARY KEY,
            airline_id TEXT NOT NULL DEFAULT 'DEFAULT',
            protocol TEXT NOT NULL,
            direction TEXT NOT NULL DEFAULT 'INBOUND',
            flight_no TEXT NOT NULL DEFAULT '',
            release_id TEXT,
            severity TEXT NOT NULL DEFAULT 'INFO',
            raw_message TEXT NOT NULL,
            parsed_json TEXT NOT NULL,
            received_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS caac_regulatory_inspections (
            inspection_id TEXT PRIMARY KEY,
            inspector_id TEXT NOT NULL,
            inspector_name TEXT NOT NULL,
            scope TEXT NOT NULL,
            target_airline_id TEXT,
            target_release_id TEXT,
            verdict TEXT NOT NULL DEFAULT 'VIEWED',
            details_json TEXT NOT NULL DEFAULT '{}',
            inspected_at_utc TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_occ_protocol_events_flight
            ON occ_protocol_events(airline_id, flight_no, received_at_utc);
        CREATE INDEX IF NOT EXISTS idx_occ_protocol_events_protocol
            ON occ_protocol_events(airline_id, protocol);
        CREATE INDEX IF NOT EXISTS idx_dispatcher_seats_status
            ON dispatcher_seats(airline_id, status);
        CREATE INDEX IF NOT EXISTS idx_caac_inspections_time
            ON caac_regulatory_inspections(inspected_at_utc DESC);
        """
    )

    is_pg = is_pg_wire_compatible(getattr(conn, "dialect", "sqlite"))
    if is_pg:
        # Keep airline_tenants and caac_regulatory_inspections accessible to platform/regulator without tenant RLS lockout.
        for tbl in ("dispatcher_seats", "occ_protocol_events"):
            conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
            conn.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            conn.execute(
                f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                f"USING (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), ''))) "
                f"WITH CHECK (airline_id = COALESCE(NULLIF(current_setting('app.current_tenant', true), ''), NULLIF(current_setting('app.airline_id', true), '')))"
            )


MIGRATIONS: List[Tuple[str, str, Callable[[Any], None]]] = [
    ("001_initial_schema", "Initial releases, signoffs, dataset_snapshots, and audit_events tables", _m001_initial),
    ("002_pki_overrides_and_tenants", "Ed25519 PKI signatures, multi-tenant airline_id, release expiry, code manifest, and audited overrides", _m002_pki_overrides_and_tenants),
    ("003_flight_following_and_revocations", "In-flight monitoring / Flight Following reports and JWT token revocation ledger", _m003_flight_following_and_revocations),
    ("004_x509_occ_and_amendments", "X.509 CA/CRL/OCSP & RFC 3161 TSA persistence, Amended Release lineage, M&E MEL/CDL work orders, and OCC event bus", _m004_x509_occ_and_amendments),
    ("005_rls_and_tenant_snapshots", "Multi-tenant RLS policies on core tables (platform-shared dataset_snapshots)", _m005_rls_and_tenant_snapshots),
    ("006_v7_persistent_opsspecs_aftn_efb", "Dual-dialect persistent OpsSpecs rules/history, tenant-isolated AFTN filings, EFB packages, and FORCE RLS", _m006_v7_persistent_opsspecs_aftn_efb),
    ("007_v8_child_rls_lmc_worm_airac_cms", "Child-table RLS + LTV evidence, immutable LMC amendments, DB WORM ledger, AIRAC dual-cycle & CMS crew rosters", _m007_v8_child_rls_lmc_worm_airac_cms),
    ("008_v9_child_rls_backfill_and_flight_legs", "Child-table airline_id backfill, flight_legs & notam_state tables, indexed runway/alternate/STD columns & composite indexes", _m008_v9_child_rls_backfill_and_flight_legs),
    ("009_v10_china_occ_governance_bus_and_partitioning", "China National OCC airline_tenants, dispatcher_seats, occ_protocol_events, caac_regulatory_inspections & tenant FORCE RLS", _m009_v10_china_occ_governance_bus_and_partitioning),
]


def run_migrations(conn: Any) -> List[str]:
    """Execute all unapplied forward migrations idempotently with cross-replica PG advisory lock."""
    if is_pg_wire_compatible(getattr(conn, "dialect", "sqlite")):
        conn.execute("SELECT pg_advisory_xact_lock(742091883104)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            applied_at_utc TEXT NOT NULL
        )
        """
    )
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    newly_applied: List[str] = []
    for version, desc, fn in MIGRATIONS:
        if version in applied:
            continue
        fn(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, description, applied_at_utc) VALUES (?, ?, ?)",
            (version, desc, _utc_iso()),
        )
        newly_applied.append(version)
    return newly_applied
