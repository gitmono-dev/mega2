use std::time::Duration;

use clap::{Arg, ArgMatches, Args, Command, FromArgMatches};

use crate::{
    common::errors::{MegaError, MegaResult},
    context::AppContext,
    server::{CommonHttpOptions, http_server},
};

const DELAY_ARG: &str = "shutdown-readiness-delay-secs";
const DELAY_ENV: &str = "MEGA_SHUTDOWN_READINESS_DELAY_SECS";

pub(super) fn readiness_delay_arg() -> Arg {
    Arg::new(DELAY_ARG)
        .long(DELAY_ARG)
        .value_name("SECONDS")
        .value_parser(clap::value_parser!(u32))
        .help("Keep accepting probes with readiness 503 before draining (MEGA_SHUTDOWN_READINESS_DELAY_SECS, default 0)")
}

pub(super) fn readiness_delay(args: &ArgMatches) -> Result<Duration, MegaError> {
    let secs = if let Some(value) = args.get_one::<u32>(DELAY_ARG) {
        *value
    } else if let Some(value) = std::env::var_os(DELAY_ENV) {
        value
            .to_str()
            .and_then(|s| s.parse::<u32>().ok())
            .ok_or_else(|| {
                MegaError::Other(format!("{DELAY_ENV} must be a non-negative 32-bit integer"))
            })?
    } else {
        0
    };
    Ok(Duration::from_secs(u64::from(secs)))
}

pub fn cli() -> Command {
    CommonHttpOptions::augment_args_for_update(Command::new("http").about("Start Mega HTTP server"))
        .arg(readiness_delay_arg())
}

pub(crate) async fn exec(ctx: AppContext, args: &ArgMatches) -> MegaResult {
    // Parse failures flow through the service cleanup tail like any other
    // post-context error (WH-13 AC2).
    let server_matchers: CommonHttpOptions = CommonHttpOptions::from_arg_matches(args)
        .map_err(|err| MegaError::Other(format!("invalid service http arguments: {err}")))?;

    tracing::info!("{server_matchers:#?}");
    http_server::start_http_with_readiness_delay(ctx, server_matchers, readiness_delay(args)?)
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::testing::{EnvVarGuard, env_lock};

    #[test]
    fn k8s_readiness_shutdown_readiness_delay_flag() {
        let lock = env_lock();
        let _clear = EnvVarGuard::remove(&lock, DELAY_ENV);
        for (command, argv) in [
            (cli(), vec!["http"]),
            (super::super::multi::cli(), vec!["multi", "http"]),
        ] {
            let args = command.clone().try_get_matches_from(&argv).unwrap();
            assert_eq!(readiness_delay(&args).unwrap(), Duration::ZERO);
            let _env = EnvVarGuard::set(&lock, DELAY_ENV, "5");
            assert_eq!(readiness_delay(&args).unwrap(), Duration::from_secs(5));
            let parse = |value| {
                command.clone().try_get_matches_from(
                    argv.iter()
                        .copied()
                        .chain(["--shutdown-readiness-delay-secs", value]),
                )
            };
            assert_eq!(
                readiness_delay(&parse("35").unwrap()).unwrap(),
                Duration::from_secs(35)
            );
            assert_eq!(
                readiness_delay(&parse("0").unwrap()).unwrap(),
                Duration::ZERO
            );
            assert!(parse("-1").is_err());
            assert!(parse("4294967296").is_err());
            let _bad = EnvVarGuard::set(&lock, DELAY_ENV, "bad");
            assert!(readiness_delay(&args).is_err());
            assert_eq!(
                readiness_delay(&parse("1").unwrap()).unwrap(),
                Duration::from_secs(1)
            );
        }
    }
}
