use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager.get_connection().execute_unprepared(r#"
CREATE TABLE mst2_projection_segment (
    key text PRIMARY KEY,
    payload bytea NOT NULL CHECK (octet_length(payload) BETWEEN 20 AND 1048576)
);
CREATE TABLE mst2_storage_locator (
    storage_domain text NOT NULL,
    identity bytea NOT NULL CHECK (octet_length(identity)=32),
    kind text NOT NULL,
    backend_id text NOT NULL,
    key text NOT NULL,
    byte_offset bigint CHECK (byte_offset >= 0),
    length bigint NOT NULL CHECK (length > 0),
    generation bigint NOT NULL CHECK (generation > 0),
    state text NOT NULL CHECK (state IN ('PENDING','VERIFIED','RETIRED')),
    raw_source bytea REFERENCES mst2_chunk_map_source(source_id) ON DELETE CASCADE,
    PRIMARY KEY (storage_domain,identity),
    CHECK ((storage_domain='git' AND kind='RAW_OBJECT' AND raw_source IS NOT NULL
            AND raw_source=identity AND byte_offset IS NULL)
        OR (storage_domain='mtp2' AND raw_source IS NULL AND length<=16384
            AND backend_id='postgres' AND generation=1
            AND ((kind='METADATA_PAGE' AND byte_offset IS NULL)
              OR (kind='SEGMENT' AND byte_offset IS NOT NULL AND byte_offset<=1048576))))
);
-- Existing authenticated receipts need an exact range probe before first use.
INSERT INTO mst2_storage_locator(storage_domain,identity,kind,backend_id,key,length,generation,state,raw_source)
SELECT 'git',s.source_id,'RAW_OBJECT',encode(s.primary_scope,'hex'),s.git_oid,
       v.size,s.receipt_generation,'PENDING',s.source_id
FROM mst2_chunk_map_source s JOIN mst2_verified_object v ON v.id=s.fact_id;

CREATE TABLE mst2_projection_directory (
    id bytea PRIMARY KEY CHECK (octet_length(id)=32),
    manifest bytea NOT NULL
);
CREATE TABLE mst2_projection_reuse (
    source_key bytea PRIMARY KEY CHECK (octet_length(source_key)=32),
    directory_id bytea NOT NULL REFERENCES mst2_projection_directory(id)
);
CREATE TABLE mst2_fixed_projection (
    snapshot_id text PRIMARY KEY,
    directory_id bytea NOT NULL REFERENCES mst2_projection_directory(id)
);
"#).await?;
        Ok(())
    }

    async fn down(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager.get_connection().execute_unprepared(
            "DROP TABLE mst2_fixed_projection, mst2_projection_reuse, mst2_projection_directory,
             mst2_storage_locator, mst2_projection_segment").await?;
        Ok(())
    }
}
