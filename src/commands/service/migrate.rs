use clap::Command;

use crate::{
    common::errors::MegaResult, config::DbConfig, jupiter::storage::init::database_connection,
};

pub fn cli() -> Command {
    Command::new("migrate").about(
        "Apply database migrations and verify startup metadata even when auto_migrate is disabled",
    )
}

pub(crate) async fn exec(mut database: DbConfig) -> MegaResult {
    // Only the explicit migration job opts into the locked startup path.
    database.auto_migrate = true;
    let connection = database_connection(&database).await?;
    connection.close().await?;
    tracing::info!("Database migrations completed");
    Ok(())
}

#[cfg(test)]
mod tests {
    use sea_orm::ConnectionTrait;

    use super::*;
    use crate::jupiter::tests::test_db_config;

    #[tokio::test]
    async fn k8s_readiness_migrate_ignores_auto_migrate_false() {
        let root = tempfile::tempdir().unwrap();
        let (mut config, _schema) = test_db_config(root.path()).await;
        config.auto_migrate = false;
        let db = database_connection(&config).await.unwrap();
        assert_eq!(
            db.execute_unprepared("DELETE FROM queue_control WHERE id = 1")
                .await
                .unwrap()
                .rows_affected(),
            1
        );
        db.close().await.unwrap();
        assert!(
            database_connection(&config)
                .await
                .unwrap_err()
                .to_string()
                .contains("queue_control seed missing")
        );

        exec(config.clone()).await.unwrap();
        assert!(!config.auto_migrate);
        // Read-only startup verifies the migration ledger, singleton and rooted family.
        database_connection(&config)
            .await
            .unwrap()
            .close()
            .await
            .unwrap();
    }
}
