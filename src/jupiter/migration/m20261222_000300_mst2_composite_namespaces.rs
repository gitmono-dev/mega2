use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager
            .get_connection()
            .execute_unprepared(
                r#"
CREATE TABLE mst2_namespace_source (
    instance_id text NOT NULL,
    source_id text NOT NULL,
    repo_id bigint NOT NULL,
    PRIMARY KEY (instance_id,source_id)
);
CREATE TABLE mst2_namespace_view (
    instance_id text NOT NULL,
    view_id text NOT NULL,
    manifest bytea NOT NULL CHECK (octet_length(manifest)<=16384),
    directory_id bytea NOT NULL REFERENCES mst2_projection_directory(id),
    sequence bigint CHECK (sequence>0),
    PRIMARY KEY (instance_id,view_id),
    UNIQUE (instance_id,sequence)
);
CREATE TABLE mst2_namespace_binding (
    instance_id text NOT NULL,
    view_id text NOT NULL,
    binding_id bytea NOT NULL CHECK (octet_length(binding_id)=32),
    manifest bytea NOT NULL CHECK (octet_length(manifest)<=16384),
    PRIMARY KEY(instance_id,view_id,binding_id),
    FOREIGN KEY(instance_id,view_id) REFERENCES mst2_namespace_view(instance_id,view_id)
);
CREATE TABLE mst2_namespace_lease (
    lease_id text PRIMARY KEY,
    snapshot_id text NOT NULL REFERENCES mst2_fixed_projection(snapshot_id),
    instance_id text NOT NULL,
    view_id text NOT NULL,
    scope text NOT NULL,
    authorization_epoch text NOT NULL,
    expires_at bigint NOT NULL,
    FOREIGN KEY(instance_id,view_id) REFERENCES mst2_namespace_view(instance_id,view_id)
);
CREATE INDEX mst2_namespace_lease_expiry ON mst2_namespace_lease(expires_at);
"#,
            )
            .await?;
        Ok(())
    }

    async fn down(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager
            .get_connection()
            .execute_unprepared(
                "DROP TABLE mst2_namespace_lease, mst2_namespace_binding, mst2_namespace_view,
             mst2_namespace_source",
            )
            .await?;
        Ok(())
    }
}
