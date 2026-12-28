use sea_orm_migration::prelude::*;

#[derive(DeriveMigrationName)]
pub struct Migration;

#[async_trait::async_trait]
impl MigrationTrait for Migration {
    async fn up(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        // A SID and its sealed storage proof can outlive many credential
        // rotations. Pin the deployment epoch to each independently issued lease.
        manager
            .get_connection()
            .execute_unprepared(
                "CREATE TABLE mst2_lease_authorization (
                lease_id text PRIMARY KEY,
                authorization_epoch text NOT NULL CHECK (authorization_epoch <> '')
             );
             INSERT INTO mst2_lease_authorization(lease_id, authorization_epoch)
             SELECT lease_id, '1' FROM mst2_lease_storage_route",
            )
            .await?;
        Ok(())
    }

    async fn down(&self, manager: &SchemaManager) -> Result<(), DbErr> {
        manager
            .get_connection()
            .execute_unprepared("DROP TABLE mst2_lease_authorization")
            .await?;
        Ok(())
    }
}
