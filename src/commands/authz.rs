use clap::{Arg, ArgMatches, Command};

use crate::{
    ceres::api_service::{cache::GitObjectCache, mono_api_service::MonoApiService},
    commands::{CommandContext, require_config},
    common::errors::{MegaError, MegaResult},
    context::AppContext,
};

pub fn cli() -> Command {
    Command::new("authz")
        .about("Manage repository authorization")
        .subcommand_required(true)
        .subcommand(
            Command::new("bootstrap-admin")
                .about("Bootstrap the first Feishu root administrator")
                .arg(Arg::new("username").required(true))
                .arg(
                    Arg::new("maintenance-epoch")
                        .long("maintenance-epoch")
                        .value_name("EPOCH")
                        .value_parser(clap::value_parser!(u64))
                        .help("Explicit MST/2 maintenance writer epoch when mst2.publication_enabled is true"),
                ),
        )
}

#[tokio::main]
pub(crate) async fn exec(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let config = require_config(ctx, "authz bootstrap-admin")?;
    let (_, args) = args
        .subcommand()
        .ok_or_else(|| MegaError::Other("missing authz command".into()))?;
    let username = args
        .get_one::<String>("username")
        .ok_or_else(|| MegaError::Other("username required".into()))?;
    let maintenance_epoch = args.get_one::<u64>("maintenance-epoch").copied();
    let app = AppContext::new(config).await?;
    let service = MonoApiService {
        storage: app.storage.clone(),
        git_object_cache: std::sync::Arc::new(GitObjectCache {
            connection: app.connection.clone(),
            prefix: std::env::var("MEGA_GIT_OBJECT_CACHE_PREFIX")
                .unwrap_or_else(|_| "git-object-rkyv:v1".to_owned()),
        }),
    };
    let result = service
        .bootstrap_root_admin_with_maintenance(username, maintenance_epoch)
        .await
        .map_err(|error| MegaError::Other(error.to_string()))?;
    println!(
        "{}",
        serde_json::to_string(&result).map_err(|e| MegaError::Other(e.to_string()))?
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    #[test]
    fn bootstrap_command_requires_username() {
        assert!(
            super::cli()
                .try_get_matches_from(["authz", "bootstrap-admin"])
                .is_err()
        );
        assert!(
            super::cli()
                .try_get_matches_from(["authz", "bootstrap-admin", "fs_123"])
                .is_ok()
        );
    }
}
