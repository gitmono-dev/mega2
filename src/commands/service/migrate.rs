use std::io::Write;

use clap::{Arg, ArgAction, ArgMatches, Command};
use uuid::Uuid;

use crate::{
    common::errors::{MegaError, MegaResult},
    config::{Config, secret::is_secret_ref_value},
    jupiter::{
        redis::{DbSnowflakeContext, snowflake_worker::EPOCH_MS},
        storage::init::database_connection,
        utils::id_generator::{SEQ_BIT_LEN, WORKER_ID_BIT_LEN},
    },
};

const CONFIRM: &str = "confirm-snowflake-cutover";
const RECOVER: &str = "recover-snowflake-through";
const JOIN: &str = "join-snowflake-generation";

fn recovery_tick(input: &str) -> Result<u64, &'static str> {
    const LIMIT: u64 = (i64::MAX >> (WORKER_ID_BIT_LEN + SEQ_BIT_LEN)) as u64;
    if input.starts_with('0') || !input.bytes().all(|b| b.is_ascii_digit()) {
        return Err("expected decimal UTC milliseconds without leading zeros");
    }
    input
        .parse::<u64>()
        .ok()
        .and_then(|ms| ms.checked_sub(EPOCH_MS))
        .filter(|tick| *tick <= LIMIT)
        .ok_or("outside the Snowflake timestamp range")
}

fn join_generation(input: &str) -> Result<Uuid, &'static str> {
    Uuid::parse_str(input)
        .ok()
        .filter(|id| !id.is_nil() && id.to_string() == input)
        .ok_or("expected the lowercase hyphenated UUID from the recovery receipt")
}

pub fn cli() -> Command {
    Command::new("migrate").about(
        "Apply database migrations and verify startup metadata even when auto_migrate is disabled",
    ).arg(
        Arg::new(CONFIRM)
            .long(CONFIRM)
            .action(ArgAction::SetTrue)
            .help("Confirm offline Snowflake cutover. Without recovery, verify a healthy binding or attest that the unbound database has never issued IDs"),
    ).arg(
        Arg::new(RECOVER)
            .long(RECOVER)
            .requires(CONFIRM)
            .value_name("epoch_ms")
            .value_parser(recovery_tick)
            .help("Supply the audited UTC millisecond bound for the entire offline Redis domain. Without --join-snowflake-generation this rotates the generation. Fence and drain all writers first"),
    ).arg(
        Arg::new(JOIN)
            .long(JOIN)
            .requires_all([CONFIRM, RECOVER])
            .value_name("uuid")
            .value_parser(join_generation)
            .help("Bind another audited database to the recovery generation before the first lease, using the same upper bound"),
    )
}

pub(crate) async fn exec(mut config: Config, args: &ArgMatches) -> MegaResult {
    let confirm = args.get_flag(CONFIRM);
    if confirm && is_secret_ref_value(&config.redis.url) {
        return Err(MegaError::Other(
            "snowflake_redis_override_required: migration does not open Vault. Securely inject MEGA_REDIS__URL for the same Redis endpoint and logical database for this command only, then remove the override".to_owned(),
        ));
    }
    // Only the explicit migration job opts into the locked startup path.
    config.database.auto_migrate = true;
    let connection = database_connection(&config.database)
        .await
        .map_err(|error| {
            if confirm {
                MegaError::Other("snowflake_migration_failed".to_owned())
            } else {
                error
            }
        })?;
    if confirm {
        let db = DbSnowflakeContext::existing(&connection, &config.database).await?;
        let (generation, outcome) = match (args.get_one::<u64>(RECOVER), args.get_one::<Uuid>(JOIN))
        {
            (Some(&through), Some(&generation)) => (
                db.join_generation(&config.redis, through, generation)
                    .await?,
                "joined",
            ),
            (Some(&through), None) => (
                db.restore_through(&config.redis, through).await?,
                "recovered",
            ),
            (None, None) => (
                db.confirm_cutover(&connection, &config.redis).await?,
                "confirmed",
            ),
            (None, Some(_)) => {
                return Err(MegaError::Other("snowflake_join_bound_required".to_owned()));
            }
        };
        let id = db.id;
        tracing::info!(snowflake_db_id = %id, snowflake_generation = %generation, outcome,
            "Snowflake cutover confirmed");
        writeln!(
            std::io::stdout().lock(),
            "snowflake_db_id={id} snowflake_generation={generation}"
        )?;
    }
    connection.close().await.map_err(|error| {
        if confirm {
            MegaError::Other("snowflake_database_close_failed".to_owned())
        } else {
            error.into()
        }
    })?;
    tracing::info!("Database migrations completed");
    Ok(())
}

#[cfg(test)]
mod tests {
    use sea_orm::ConnectionTrait;

    use super::*;
    use crate::{config::testing::isolated_config, jupiter::tests::test_db_config};

    #[test]
    fn k8s_readiness_confirm_snowflake_cutover_flag() {
        let plain = cli().try_get_matches_from(["migrate"]).unwrap();
        assert!(!plain.get_flag(CONFIRM));
        let explicit = cli()
            .try_get_matches_from(["migrate", "--confirm-snowflake-cutover"])
            .unwrap();
        assert!(explicit.get_flag(CONFIRM));
        assert!(
            cli()
                .try_get_matches_from(["migrate", "--confirm-snowflake-cutover=false"])
                .is_err()
        );
    }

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

        let mut loaded = isolated_config(root.path().join("config"));
        loaded.database = config.clone();
        loaded.redis.url = "redis://127.0.0.1:0".to_owned();
        let plain = cli().try_get_matches_from(["migrate"]).unwrap();
        exec(loaded, &plain).await.unwrap();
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
