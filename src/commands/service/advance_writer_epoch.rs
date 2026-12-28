use std::sync::Arc;

use clap::{Arg, ArgAction, ArgMatches, Command};

use crate::{
    commands::{CommandContext, require_config},
    common::errors::{MegaError, MegaResult},
    jupiter::storage::{
        base_storage::{BaseStorage, StorageConnector},
        init::postgres_connection,
        mono_storage::MonoStorage,
    },
};

pub fn cli() -> Command {
    Command::new("advance-writer-epoch")
        .about("Monotonically advance the MST/2 writer fencing epoch (spec 09 §9)")
        .arg(
            Arg::new("epoch")
                .long("epoch")
                .value_name("EPOCH")
                .value_parser(clap::value_parser!(u64))
                .help("Explicit positive target epoch (must strictly exceed the stored epoch; defaults to current + 1)"),
        )
        .arg(
            Arg::new("namespace")
                .long("namespace")
                .value_name("SCOPE")
                .help("Advance only this scope. Omit to set the global floor for existing and future namespaces"),
        )
        .arg(
            Arg::new("yes")
                .long("yes")
                .action(ArgAction::SetTrue)
                .help("Confirm old writers are drained and their database write privileges withdrawn"),
        )
}

/// Fails unless `--yes` confirms that every older writer has been stopped.
fn require_confirmation(args: &ArgMatches) -> MegaResult {
    if args.get_flag("yes") {
        Ok(())
    } else {
        Err(MegaError::Other(
            "MST2_WRITER_EPOCH_CONFIRMATION_REQUIRED: stop every older writer, then rerun with --yes"
                .into(),
        ))
    }
}

pub(crate) async fn exec(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    require_confirmation(args)?;
    let config = require_config(ctx, "service advance-writer-epoch")?;
    let target_epoch = args
        .get_one::<u64>("epoch")
        .copied()
        .map(|value| {
            i64::try_from(value).ok().filter(|v| *v > 0).ok_or_else(|| {
                MegaError::Other(
                    "MST2_WRITER_EPOCH_INVALID: --epoch must fit in positive signed 64-bit integer"
                        .into(),
                )
            })
        })
        .transpose()?;
    let namespace = args.get_one::<String>("namespace").map(String::as_str);

    let db = Arc::new(postgres_connection(&config.database).await?);
    let mono = MonoStorage {
        base: BaseStorage::new(db.clone()).with_mst2_publication(
            config.mst2.publication_enabled,
            config.mst2.writer_epoch_i64(),
        ),
    };
    let result = mono
        .advance_writer_epoch(target_epoch, namespace)
        .await
        .map_err(|error| MegaError::Other(error.to_string()));
    let close = db.close_by_ref().await;
    let outcome = result?;
    close?;

    println!(
        "{}",
        serde_json::json!({
            "previous_epoch": outcome.previous_epoch,
            "new_epoch": outcome.new_epoch,
            "updated_namespaces": outcome.updated_namespaces,
            "native_head_updated": outcome.native_head_updated,
            "namespace": namespace.unwrap_or("*"),
        })
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn advance_writer_epoch_cli_parses_default_and_explicit_args() {
        let m1 = cli()
            .try_get_matches_from(["advance-writer-epoch"])
            .unwrap();
        assert!(m1.get_one::<u64>("epoch").is_none());
        assert!(m1.get_one::<String>("namespace").is_none());

        let m2 = cli()
            .try_get_matches_from([
                "advance-writer-epoch",
                "--epoch",
                "4",
                "--namespace",
                "/project",
                "--yes",
            ])
            .unwrap();
        assert_eq!(m2.get_one::<u64>("epoch").copied(), Some(4));
        assert_eq!(
            m2.get_one::<String>("namespace").map(String::as_str),
            Some("/project")
        );
        assert!(m2.get_flag("yes"));
    }

    #[test]
    fn advance_writer_epoch_requires_confirmation() {
        let unconfirmed = cli()
            .try_get_matches_from(["advance-writer-epoch", "--epoch", "4"])
            .unwrap();
        let error = require_confirmation(&unconfirmed).unwrap_err().to_string();
        assert!(
            error.contains("MST2_WRITER_EPOCH_CONFIRMATION_REQUIRED"),
            "{error}"
        );
        let confirmed = cli()
            .try_get_matches_from(["advance-writer-epoch", "--yes"])
            .unwrap();
        require_confirmation(&confirmed).unwrap();
    }
}
