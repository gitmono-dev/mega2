//! TRB-53: admission singleton, volume reading, sample function, and publish rows.
//! `up` creates the objects in `current_schema()` and does not insert a threshold
//! row or a publish row. Forward-only; `down` is a no-op.

use sea_orm_migration::prelude::*;

pub const MIGRATION_NAME: &str = "m20261202_000600_trace_typed_admission";

const ADMISSION_TABLES: [&str; 3] = [
    "trace_typed_admission",
    "mega2_volume_reading",
    "mega2_admission_publish",
];

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        let conn = manager.get_connection();
        for table in ADMISSION_TABLES {
            let conflict = conn
                .query_one_raw(sea_orm::Statement::from_sql_and_values(
                    sea_orm::DbBackend::Postgres,
                    "SELECT c.relkind::text AS relkind
                     FROM pg_class c
                     JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = current_schema()
                       AND c.relname = $1
                       AND c.relkind NOT IN ('r', 'p')",
                    [table.into()],
                ))
                .await?;
            if let Some(row) = conflict {
                let kind: String = row.try_get("", "relkind")?;
                return Err(DbErr::Custom(format!(
                    "{table} catalog name conflict with non-table relkind '{kind}'"
                )));
            }
        }

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS trace_typed_admission (
                singleton boolean PRIMARY KEY,
                archive_delay_seconds integer NULL,
                archive_gate text NULL,
                reserved_bytes bigint NULL,
                reserved_byte_limit bigint NULL,
                data_free_bytes bigint NULL,
                wal_free_bytes bigint NULL,
                data_probe_id text NULL,
                wal_probe_id text NULL,
                probe_fresh_seconds integer NULL,
                instance_limit integer NULL,
                wal_coefficient integer NULL,
                external_wal_bytes bigint NULL,
                data_coefficient integer NULL,
                external_data_bytes bigint NULL,
                data_sampled_at timestamptz NULL,
                wal_sampled_at timestamptz NULL,
                sample_admitted_count bigint NULL,
                sample_closed boolean NULL,
                last_finished_at timestamptz NULL,
                data_unconfirmed_bytes bigint NULL,
                wal_unconfirmed_bytes bigint NULL,
                data_seen_relation_bytes bigint NULL,
                wal_seen_directory_bytes bigint NULL,
                data_fixed_bytes bigint NULL,
                data_per_object_bytes bigint NULL,
                wal_fixed_bytes bigint NULL,
                wal_per_object_bytes bigint NULL,
                CONSTRAINT trace_typed_admission_one CHECK (singleton),
                CONSTRAINT trace_typed_admission_archive_delay CHECK (
                    archive_delay_seconds IS NULL OR archive_delay_seconds > 0
                ),
                CONSTRAINT trace_typed_admission_archive_gate CHECK (
                    archive_gate IS NULL OR archive_gate IN ('open', 'closed')
                ),
                CONSTRAINT trace_typed_admission_reserved_bytes CHECK (
                    reserved_bytes IS NULL OR reserved_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_reserved_byte_limit CHECK (
                    reserved_byte_limit IS NULL OR reserved_byte_limit >= 0
                ),
                CONSTRAINT trace_typed_admission_data_free CHECK (
                    data_free_bytes IS NULL OR data_free_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_wal_free CHECK (
                    wal_free_bytes IS NULL OR wal_free_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_data_probe CHECK (
                    data_probe_id IS NULL OR length(data_probe_id) > 0
                ),
                CONSTRAINT trace_typed_admission_wal_probe CHECK (
                    wal_probe_id IS NULL OR length(wal_probe_id) > 0
                ),
                CONSTRAINT trace_typed_admission_probe_fresh CHECK (
                    probe_fresh_seconds IS NULL OR probe_fresh_seconds > 0
                ),
                CONSTRAINT trace_typed_admission_instance_limit CHECK (
                    instance_limit IS NULL OR instance_limit >= 1
                ),
                CONSTRAINT trace_typed_admission_wal_coefficient CHECK (
                    wal_coefficient IS NULL OR wal_coefficient >= 1
                ),
                CONSTRAINT trace_typed_admission_external_wal CHECK (
                    external_wal_bytes IS NULL OR external_wal_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_data_coefficient CHECK (
                    data_coefficient IS NULL OR data_coefficient >= 1
                ),
                CONSTRAINT trace_typed_admission_external_data CHECK (
                    external_data_bytes IS NULL OR external_data_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_sample_count CHECK (
                    sample_admitted_count IS NULL OR sample_admitted_count >= 0
                ),
                CONSTRAINT trace_typed_admission_data_unconfirmed CHECK (
                    data_unconfirmed_bytes IS NULL OR data_unconfirmed_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_wal_unconfirmed CHECK (
                    wal_unconfirmed_bytes IS NULL OR wal_unconfirmed_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_data_seen CHECK (
                    data_seen_relation_bytes IS NULL OR data_seen_relation_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_wal_seen CHECK (
                    wal_seen_directory_bytes IS NULL OR wal_seen_directory_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_data_fixed CHECK (
                    data_fixed_bytes IS NULL OR data_fixed_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_data_per_object CHECK (
                    data_per_object_bytes IS NULL OR data_per_object_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_wal_fixed CHECK (
                    wal_fixed_bytes IS NULL OR wal_fixed_bytes >= 0
                ),
                CONSTRAINT trace_typed_admission_wal_per_object CHECK (
                    wal_per_object_bytes IS NULL OR wal_per_object_bytes >= 0
                )
            )",
        )
        .await?;

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS mega2_volume_reading (
                probe_id text NOT NULL,
                free_bytes bigint NOT NULL,
                used_bytes bigint NOT NULL,
                sampled_at timestamptz NOT NULL,
                volume_id text NOT NULL,
                PRIMARY KEY (probe_id, sampled_at),
                CONSTRAINT mega2_volume_reading_probe CHECK (length(probe_id) > 0),
                CONSTRAINT mega2_volume_reading_volume CHECK (length(volume_id) > 0),
                CONSTRAINT mega2_volume_reading_free CHECK (free_bytes >= 0),
                CONSTRAINT mega2_volume_reading_used CHECK (used_bytes >= 0)
            )",
        )
        .await?;

        conn.execute_unprepared(
            "CREATE TABLE IF NOT EXISTS mega2_admission_publish (
                reservation_id text PRIMARY KEY,
                status text NOT NULL,
                finished_at timestamptz NULL,
                counted_at timestamptz NULL,
                transaction_id bigint NULL,
                stream_id text NOT NULL,
                idempotency_key text NOT NULL,
                commit_tree_raw_bytes bigint NOT NULL,
                journal_id text NULL,
                object_count bigint NOT NULL,
                started boolean NOT NULL,
                CONSTRAINT mega2_admission_publish_reservation CHECK (length(reservation_id) > 0),
                CONSTRAINT mega2_admission_publish_status CHECK (
                    status IN ('pending', 'finished')
                ),
                CONSTRAINT mega2_admission_publish_stream CHECK (length(stream_id) > 0),
                CONSTRAINT mega2_admission_publish_key CHECK (length(idempotency_key) > 0),
                CONSTRAINT mega2_admission_publish_raw CHECK (commit_tree_raw_bytes >= 0),
                CONSTRAINT mega2_admission_publish_journal CHECK (
                    journal_id IS NULL OR length(journal_id) > 0
                ),
                CONSTRAINT mega2_admission_publish_objects CHECK (object_count >= 0)
            )",
        )
        .await?;

        conn.execute_unprepared(
            "DO $body$
             DECLARE
                 schema_name text := current_schema();
                 ddl text;
             BEGIN
                 ddl := format($fmt$
                     CREATE OR REPLACE FUNCTION %I.mega2_volume_sample(probe text)
                     RETURNS TABLE (
                         free_bytes bigint,
                         used_bytes bigint,
                         sampled_at timestamptz,
                         volume_id text
                     )
                     LANGUAGE sql
                     SECURITY INVOKER
                     SET search_path TO %I, pg_temp
                     AS $fn$
                         SELECT reading.free_bytes,
                                reading.used_bytes,
                                reading.sampled_at,
                                reading.volume_id
                         FROM mega2_volume_reading AS reading
                         WHERE reading.probe_id = probe
                         ORDER BY reading.sampled_at DESC
                         LIMIT 1
                     $fn$
                 $fmt$, schema_name, schema_name);
                 EXECUTE ddl;
             END
             $body$",
        )
        .await?;

        conn.execute_unprepared(
            "DO $body$
             BEGIN
                 CREATE ROLE mega2_publisher NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
             EXCEPTION
                 WHEN duplicate_object OR unique_violation THEN
                     NULL;
             END
             $body$",
        )
        .await?;

        conn.execute_unprepared("REVOKE ALL ON FUNCTION mega2_volume_sample(text) FROM PUBLIC")
            .await?;
        conn.execute_unprepared(
            "GRANT EXECUTE ON FUNCTION mega2_volume_sample(text) TO mega2_publisher",
        )
        .await?;
        conn.execute_unprepared("GRANT SELECT ON TABLE mega2_volume_reading TO mega2_publisher")
            .await?;
        conn.execute_unprepared(
            "DO $body$
             BEGIN
                 EXECUTE format(
                     'GRANT USAGE ON SCHEMA %I TO mega2_publisher',
                     current_schema()
                 );
             END
             $body$",
        )
        .await?;
        // Schema USAGE changes nspacl. The qualified authority catalog hashes
        // that ACL, so the seal has to be measured again or the next bootstrap
        // rejects the database. No qualified namespace exists yet on a fresh
        // migrate; an already admitted namespace keeps its own fingerprint.
        conn.execute_unprepared(
            "DO $body$
             DECLARE
                 core_oid oid;
                 q_oid oid;
                 q_schema text;
                 authority bytea;
                 full_catalog bytea;
             BEGIN
                 SELECT n.oid INTO core_oid
                 FROM pg_catalog.pg_namespace AS n
                 WHERE n.nspname = current_schema();
                 SELECT ns.metadata_schema_oid, ns.metadata_schema
                   INTO q_oid, q_schema
                 FROM mst2_metadata_namespace AS ns
                 WHERE ns.graph_domain = 'qualified-v1';
                 -- Measure while the immutability triggers are still enabled.
                 -- Disabling them changes pg_trigger, which this catalog hashes.
                 IF q_oid IS NULL THEN
                     authority := mst2_route_family_catalog(core_oid, 0::oid);
                 ELSE
                     authority := mst2_route_family_catalog(core_oid, 0::oid, q_oid);
                     full_catalog := mst2_route_family_catalog(core_oid, q_oid);
                 END IF;
                 ALTER TABLE mst2_qualified_family_policy
                     DISABLE TRIGGER mst2_route_family_policy_immutable;
                 UPDATE mst2_qualified_family_policy
                    SET authority_catalog = authority
                  WHERE singleton = 1;
                 ALTER TABLE mst2_qualified_family_policy
                     ENABLE TRIGGER mst2_route_family_policy_immutable;
                 IF q_oid IS NOT NULL THEN
                     EXECUTE format(
                         'ALTER TABLE %I.mst2_metadata_family_identity DISABLE TRIGGER mst2_00_family_barrier',
                         q_schema
                     );
                     EXECUTE format(
                         'ALTER TABLE %I.mst2_metadata_family_identity DISABLE TRIGGER mst2_metadata_identity_immutable',
                         q_schema
                     );
                     ALTER TABLE mst2_metadata_namespace DISABLE TRIGGER mst2_00_route_statement_barrier;
                     ALTER TABLE mst2_metadata_namespace DISABLE TRIGGER mst2_route_immutable;
                     UPDATE mst2_metadata_namespace
                        SET catalog_fingerprint = full_catalog
                      WHERE graph_domain = 'qualified-v1';
                     ALTER TABLE mst2_metadata_namespace ENABLE TRIGGER mst2_route_immutable;
                     ALTER TABLE mst2_metadata_namespace ENABLE TRIGGER mst2_00_route_statement_barrier;
                     EXECUTE format(
                         'ALTER TABLE %I.mst2_metadata_family_identity ENABLE TRIGGER mst2_metadata_identity_immutable',
                         q_schema
                     );
                     EXECUTE format(
                         'ALTER TABLE %I.mst2_metadata_family_identity ENABLE TRIGGER mst2_00_family_barrier',
                         q_schema
                     );
                 END IF;
             END
             $body$",
        )
        .await?;
        Ok(())
    }

    async fn down(&self, _manager: &SchemaManager) -> Result<(), DbErr> {
        Ok(())
    }
}
