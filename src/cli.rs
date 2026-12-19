//! Cli module is responsible for parsing command line arguments and executing the appropriate.

use std::{
    env,
    path::PathBuf,
    sync::{Arc, OnceLock},
};

use clap::{Arg, ArgMatches, Command};
use tokio::sync::watch;
use tracing_subscriber::{
    filter::LevelFilter,
    fmt::writer::BoxMakeWriter,
    layer::{Layer, SubscriberExt},
    util::SubscriberInitExt,
};

use crate::{
    commands::{
        CommandContext, LoadMode, LoadedConfigPaths, LoadedConfigSummary, builtin, builtin_exec,
        load_mode, unknown_subcommand,
    },
    common::errors::{MegaError, MegaResult},
    config::{
        Config, LogConfig,
        loader::{ConfigInput, ConfigLoader, LoadedConfig},
        mega_cache,
        reload::{ConfigReloadReport, ConfigReloadSubscriber},
    },
    jupiter::redis::snowflake_worker::close_command_worker,
};

static SIGNAL_HANDLER: OnceLock<Result<(), String>> = OnceLock::new();
/// Service shutdown and import-repo interrupt requests are sticky even
/// during synchronous config loading, before the async command subscribes.
static SERVICE_SIGINT: OnceLock<watch::Sender<bool>> = OnceLock::new();
type LogReloadFn = dyn Fn(&LogConfig) -> Result<(), MegaError> + Send + Sync + 'static;
static LOG_RELOAD: OnceLock<Arc<LogReloadFn>> = OnceLock::new();

/// Subscribes to the service Ctrl+C recording channel. `Some` only after a
/// service invocation installed the recording handler.
pub(crate) fn service_sigint_receiver() -> Option<watch::Receiver<bool>> {
    SERVICE_SIGINT.get().map(watch::Sender::subscribe)
}

/// Records a service Ctrl+C on the watch channel. `send_replace` retains the
/// value even with zero receivers, so a signal arriving before the service
/// subscribes is still observed when it does.
fn record_service_sigint() {
    if let Some(tx) = SERVICE_SIGINT.get() {
        tx.send_replace(true);
    }
}

pub fn parse(args: Option<Vec<&str>>) -> MegaResult {
    let matches = match args {
        Some(args) => cli()
            .no_binary_name(true)
            .try_get_matches_from(args)
            .unwrap_or_else(|e| e.exit()),
        None => cli().try_get_matches().unwrap_or_else(|e| e.exit()),
    };

    let (cmd, subcommand_args) = match matches.subcommand() {
        Some((cmd, args)) => (cmd, args),
        _ => {
            install_signal_handler(SignalMode::OneShot)?;
            let (config, loaded) = load_config(&matches)?;
            init_log(&config.log);
            tracing::info!(
                source = ?loaded.source,
                path = %loaded.path.display(),
                "config loaded"
            );
            return Ok(());
        }
    };

    let mode = load_mode(cmd, subcommand_args).ok_or_else(|| unknown_subcommand(cmd))?;
    let signals = match (cmd, subcommand_args.subcommand_name()) {
        ("service", Some("http" | "ssh" | "multi")) => SignalMode::Service,
        ("import-repo", _) => SignalMode::ImportRepo,
        _ => SignalMode::OneShot,
    };
    install_signal_handler(signals)?;
    let ctx = match mode {
        LoadMode::None => CommandContext {
            config: None,
            config_path: matches.get_one::<PathBuf>("config").cloned(),
            config_profile_path: None,
            // Nothing was loaded, so there is no provenance to report. An empty
            // summary would be a claim about a config this process never read.
            config_summary: None,
        },
        LoadMode::ConfigPath | LoadMode::RawSources | LoadMode::VaultBootstrap => {
            let loaded = load_config_path(&matches)?;
            let config_summary = summarize(&loaded);
            let config_profile_path = loaded.profile.map(|profile| profile.path);
            CommandContext {
                config: None,
                config_path: Some(loaded.path),
                config_profile_path,
                config_summary: Some(config_summary),
            }
        }
        LoadMode::ParsedConfig | LoadMode::ParsedExistingConfig | LoadMode::FullAppContext => {
            // Audit modes and the one-shot initializer must not invent a
            // default config.toml. FullAppContext stays on `load()`.
            let (config, loaded) = if cmd == "authz-audit" {
                load_config_readonly(&matches)?
            } else if matches!(mode, LoadMode::ParsedExistingConfig) {
                load_config_existing(&matches)?
            } else {
                load_config(&matches)?
            };
            init_log(&config.log);
            tracing::info!(
                source = ?loaded.source,
                path = %loaded.path.display(),
                "config loaded"
            );
            let config_summary = summarize(&loaded);
            CommandContext {
                config: Some(config),
                config_path: Some(loaded.path),
                config_profile_path: loaded.profile.map(|profile| profile.path),
                config_summary: Some(config_summary),
            }
        }
    };

    // The command's runtime and producers are gone before we return its slot.
    let result = exec_subcommand(ctx, cmd, subcommand_args);
    let code = result
        .as_ref()
        .err()
        .map_or(0, MegaError::process_exit_code);
    let actual = close_command_worker(code);
    if actual != code {
        let reason = if actual == 1 {
            "Snowflake worker lease lost"
        } else {
            "command interrupted during worker shutdown"
        };
        let message = match result {
            Ok(()) => reason.to_owned(),
            Err(error) => format!("{error}\n{reason}"),
        };
        return Err(MegaError::cli_exit(actual, message));
    }
    result
}

/// Carry the loader's own answer forward instead of re-deriving it.
///
/// Re-deriving provenance downstream from the command line would give the
/// *intent*; this is what the loader actually resolved, which is what a report
/// has to describe.
fn summarize(loaded: &LoadedConfig) -> LoadedConfigSummary {
    LoadedConfigSummary {
        source: loaded.source,
        profile_name: loaded.profile.as_ref().map(|profile| profile.name.clone()),
        paths: LoadedConfigPaths {
            config: loaded.path.clone(),
            profile: loaded.profile.as_ref().map(|profile| profile.path.clone()),
        },
    }
}

fn load_config_path(matches: &ArgMatches) -> Result<LoadedConfig, MegaError> {
    let cli_path = matches.get_one::<PathBuf>("config").cloned();
    let input = ConfigInput {
        cli_path,
        env_path: std::env::var_os("MEGA_CONFIG").map(PathBuf::from),
        cli_profile: matches.get_one::<String>("profile").cloned(),
        env_profile: std::env::var("MEGA_PROFILE").ok(),
    };
    Ok(ConfigLoader::new(input).load()?)
}

fn load_config_path_readonly(matches: &ArgMatches) -> Result<LoadedConfig, MegaError> {
    let cli_path = matches.get_one::<PathBuf>("config").cloned();
    let input = ConfigInput {
        cli_path,
        env_path: std::env::var_os("MEGA_CONFIG").map(PathBuf::from),
        cli_profile: matches.get_one::<String>("profile").cloned(),
        env_profile: std::env::var("MEGA_PROFILE").ok(),
    };
    Ok(ConfigLoader::new(input).load_readonly()?)
}

fn parse_loaded_config(loaded: LoadedConfig) -> Result<(Config, LoadedConfig), MegaError> {
    let config = Config::new_with_profile(
        loaded.path.to_str().ok_or_else(|| {
            MegaError::Other(format!(
                "Config path contains invalid UTF-8: {:?}",
                loaded.path
            ))
        })?,
        loaded
            .profile
            .as_ref()
            .map(|profile| profile.path.as_path()),
    )?;

    crate::config::validate::validate_log_format(&config.log.format)?;
    Ok((config, loaded))
}

fn load_config(matches: &ArgMatches) -> Result<(Config, LoadedConfig), MegaError> {
    parse_loaded_config(load_config_path(matches)?)
}

fn load_config_readonly(matches: &ArgMatches) -> Result<(Config, LoadedConfig), MegaError> {
    parse_loaded_config(load_config_path_readonly(matches)?)
}

fn load_config_existing(matches: &ArgMatches) -> Result<(Config, LoadedConfig), MegaError> {
    let cli_path = matches.get_one::<PathBuf>("config").cloned();
    let input = ConfigInput {
        cli_path,
        env_path: std::env::var_os("MEGA_CONFIG").map(PathBuf::from),
        cli_profile: matches.get_one::<String>("profile").cloned(),
        env_profile: std::env::var("MEGA_PROFILE").ok(),
    };
    parse_loaded_config(ConfigLoader::new(input).load_existing()?)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum SignalMode {
    OneShot,
    ImportRepo,
    Service,
}

impl SignalMode {
    fn exit_code(self, terminate: bool) -> Option<i32> {
        match (self, terminate) {
            (Self::Service, _) | (Self::ImportRepo, false) => None,
            (_, true) => Some(143),
            (_, false) => Some(130),
        }
    }

    fn handle(self, terminate: bool) {
        if let Some(code) = self.exit_code(terminate) {
            std::process::exit(close_command_worker(code));
        }
        record_service_sigint();
    }
}

fn install_signal_handler(mode: SignalMode) -> MegaResult {
    SIGNAL_HANDLER
        .get_or_init(|| {
            if mode != SignalMode::OneShot {
                SERVICE_SIGINT.get_or_init(|| watch::channel(false).0);
            }
            start_signal_listener(mode).map_err(|e| e.to_string())
        })
        .clone()
        .map_err(|message| MegaError::Other(format!("signal setup failed: {message}")))
}

#[cfg(unix)]
fn start_signal_listener(mode: SignalMode) -> std::io::Result<()> {
    use tokio::signal::unix::{SignalKind, signal};

    // Commands create their own runtimes after config I/O. Register both
    // streams synchronously and keep their driver alive across that boundary.
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_io()
        .build()?;
    let (mut interrupt, mut terminate) = {
        let _entered = runtime.enter();
        (
            signal(SignalKind::interrupt())?,
            signal(SignalKind::terminate())?,
        )
    };
    std::thread::Builder::new()
        .name("mega2-signals".into())
        .spawn(move || {
            while let Some(terminate) = runtime.block_on(async {
                tokio::select! {
                    Some(()) = interrupt.recv() => Some(false),
                    Some(()) = terminate.recv() => Some(true),
                    else => None,
                }
            }) {
                mode.handle(terminate);
            }
        })?;
    Ok(())
}

#[cfg(not(unix))]
fn start_signal_listener(mode: SignalMode) -> Result<(), ctrlc::Error> {
    ctrlc::set_handler(move || mode.handle(false))
}

pub(crate) fn init_log(config: &LogConfig) {
    let (subscriber, reload) = reloadable_log(config, log_writer);
    if subscriber.try_init().is_ok() {
        let _ = LOG_RELOAD.set(reload);
    } else {
        tracing::debug!("tracing subscriber was already initialized");
    }
}

fn reloadable_log(
    config: &LogConfig,
    writer: impl Fn(&LogConfig) -> BoxMakeWriter + Send + Sync + 'static,
) -> (
    impl tracing::Subscriber + Send + Sync + 'static,
    Arc<LogReloadFn>,
) {
    // Live spans retain fields encoded by the formatter selected at startup.
    let json = config.format == "json";
    let format_layer = move |log: &LogConfig| log_format_layer(log, json, writer(log));
    let (filter_layer, filter_reload_handle) =
        tracing_subscriber::reload::Layer::new(log_level_filter(config));
    let (layer, format_reload_handle) =
        tracing_subscriber::reload::Layer::new(format_layer(config));
    let subscriber = tracing_subscriber::registry()
        .with(layer)
        .with(filter_layer);
    let reload = Arc::new(move |config: &LogConfig| {
        filter_reload_handle
            .reload(log_level_filter(config))
            .map_err(|error| {
                MegaError::Other(format!("failed to reload log level filter: {error}"))
            })?;
        format_reload_handle
            .reload(format_layer(config))
            .map_err(|error| {
                MegaError::Other(format!("failed to reload log format layer: {error}"))
            })
    });
    (subscriber, reload)
}

pub(crate) fn config_reload_log_subscriber() -> ConfigReloadSubscriber {
    ConfigReloadSubscriber::new(
        "log",
        |next, report| reload_log_if_needed(&next.log, report),
        |current, report| reload_log_if_needed(&current.log, report),
    )
}

fn reload_log_if_needed(config: &LogConfig, report: &ConfigReloadReport) -> Result<(), MegaError> {
    if !report
        .applied_fields
        .iter()
        .any(|field| matches!(*field, "log.level" | "log.print_std" | "log.with_ansi"))
    {
        return Ok(());
    }

    reload_log(config)
}

fn reload_log(config: &LogConfig) -> Result<(), MegaError> {
    if let Some(reload) = LOG_RELOAD.get() {
        reload(config)
    } else {
        tracing::debug!(
            "log reload requested before reloadable tracing subscriber was initialized"
        );
        Ok(())
    }
}

fn log_format_layer(
    config: &LogConfig,
    json: bool,
    writer: BoxMakeWriter,
) -> Box<dyn Layer<tracing_subscriber::Registry> + Send + Sync> {
    let layer = tracing_subscriber::fmt::layer().with_writer(writer);
    if json {
        layer.json().with_ansi(false).boxed()
    } else {
        layer.with_ansi(ansi_enabled(config)).boxed()
    }
}

/// ANSI colors belong on a terminal and nowhere else.
///
/// There is a single writer, chosen by `print_std`, so applying `with_ansi`
/// unconditionally wrote escape sequences into the rotating log files — where
/// they split structured fields (`action=` became `\e[3maction\e[0m\e[2m=\e[0m`)
/// and defeated grep-based log processing. `log.with_ansi` is documented as
/// having no effect on file logs; this makes that true.
fn ansi_enabled(config: &LogConfig) -> bool {
    config.print_std && config.with_ansi
}

fn log_writer(config: &LogConfig) -> BoxMakeWriter {
    if config.print_std {
        BoxMakeWriter::new(std::io::stdout)
    } else {
        BoxMakeWriter::new(tracing_appender::rolling::hourly(
            mega_cache().join("logs"),
            "mono-logs",
        ))
    }
}

fn log_level_filter(config: &LogConfig) -> LevelFilter {
    match config.level.as_str() {
        "trace" => LevelFilter::TRACE,
        "debug" => LevelFilter::DEBUG,
        "info" => LevelFilter::INFO,
        "warn" => LevelFilter::WARN,
        "error" => LevelFilter::ERROR,
        _ => LevelFilter::INFO,
    }
}

fn cli() -> Command {
    Command::new(env!("CARGO_PKG_NAME"))
        .version(env!("CARGO_PKG_VERSION"))
        .author(env!("CARGO_PKG_AUTHORS"))
        .about(env!("CARGO_PKG_DESCRIPTION"))
        .subcommands(builtin())
        .arg(
            Arg::new("config")
                .short('c')
                .long("config")
                .value_parser(clap::value_parser!(PathBuf))
                .help("Sets a config file work directory"),
        )
        .arg(
            Arg::new("profile")
                .long("profile")
                .value_name("NAME")
                .help("Loads config.<profile>.toml next to the selected config file"),
        )
}

fn exec_subcommand(ctx: CommandContext, cmd: &str, args: &ArgMatches) -> MegaResult {
    if let Some(f) = builtin_exec(cmd) {
        f(ctx, args)
    } else {
        Err(unknown_subcommand(cmd))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{
        template::config_init_template,
        testing::{EnvVarGuard, env_lock},
    };

    #[test]
    fn k8s_readiness_oneshot_sigterm_exit_143() {
        assert_eq!(SignalMode::OneShot.exit_code(true), Some(143));
        assert_eq!(SignalMode::OneShot.exit_code(false), Some(130));
        assert_eq!(SignalMode::ImportRepo.exit_code(true), Some(143));
        assert_eq!(SignalMode::ImportRepo.exit_code(false), None);
        assert_eq!(SignalMode::Service.exit_code(true), None);
        assert_eq!(SignalMode::Service.exit_code(false), None);
    }

    #[test]
    fn service_sigint_recorded_before_subscription_is_visible() {
        let _ = SERVICE_SIGINT.get_or_init(|| watch::channel(false).0);
        record_service_sigint();
        let rx = service_sigint_receiver().expect("receiver after init");
        assert!(
            *rx.borrow(),
            "a signal recorded before subscription must be retained"
        );
    }

    #[test]
    fn import_repo_remove_cli_parses() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "--config",
                "/etc/mega2/config.toml",
                "import-repo",
                "remove",
                "--path",
                "/third-party/acme/lib",
                "--yes",
            ])
            .expect("import-repo remove parses");
        assert_eq!(
            matches.get_one::<PathBuf>("config"),
            Some(&PathBuf::from("/etc/mega2/config.toml"))
        );
        let (cmd, args) = matches.subcommand().expect("import-repo");
        assert_eq!(cmd, "import-repo");
        let (sub, remove) = args.subcommand().expect("remove");
        assert_eq!(sub, "remove");
        assert_eq!(
            remove.get_one::<String>("path").map(String::as_str),
            Some("/third-party/acme/lib")
        );
        assert!(remove.get_flag("yes"));
        assert_eq!(remove.get_one::<u32>("max-rounds"), Some(&1000));
        assert_eq!(remove.get_one::<i64>("cleanup-id"), None);

        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "--cleanup-id",
                "42",
                "--max-rounds",
                "5",
                "--yes",
            ])
            .expect("continuation parses");
        let remove = matches
            .subcommand_matches("import-repo")
            .and_then(|args| args.subcommand_matches("remove"))
            .expect("remove");
        assert_eq!(remove.get_one::<u32>("max-rounds"), Some(&5));
        assert_eq!(remove.get_one::<i64>("cleanup-id"), Some(&42));

        for argv in [
            vec!["import-repo", "remove", "--path", "/third-party/a"],
            vec!["import-repo", "remove", "--yes"],
            vec!["import-repo"],
            vec![
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "--yes",
                "--max-rounds",
                "0",
            ],
            vec![
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "--yes",
                "--cleanup-id",
                "0",
            ],
            vec![
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "--yes",
                "--cleanup-id",
                "x",
            ],
            vec![
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "--yes",
                "--config",
                "c.toml",
            ],
            vec![
                "import-repo",
                "remove",
                "--path",
                "/third-party/a",
                "/third-party/b",
                "--yes",
            ],
        ] {
            let error = cli()
                .no_binary_name(true)
                .try_get_matches_from(&argv)
                .expect_err("usage error");
            assert_eq!(error.exit_code(), 2, "{argv:?}");
        }
    }

    /// plan-20260923 FU-08: `path provision --server <URL> <PATH>` parses
    /// without `--config`, and there is no argv option for the token.
    #[test]
    fn path_provision_parses() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "path",
                "provision",
                "--server",
                "http://127.0.0.1:9000",
                "/project/team/demo",
            ])
            .expect("path provision parses");
        let (cmd, args) = matches.subcommand().expect("path");
        assert_eq!(cmd, "path");
        let (sub, provision) = args.subcommand().expect("provision");
        assert_eq!(sub, "provision");
        assert_eq!(
            provision.get_one::<String>("server").map(String::as_str),
            Some("http://127.0.0.1:9000")
        );
        assert_eq!(
            provision.get_one::<String>("path").map(String::as_str),
            Some("/project/team/demo")
        );
        for extra in [["--token", "t"], ["--password", "t"]] {
            let mut argv = vec!["path", "provision", "--server", "http://s", "/p"];
            argv.extend(extra);
            assert!(
                cli()
                    .no_binary_name(true)
                    .try_get_matches_from(argv)
                    .is_err(),
                "{extra:?} must not be accepted"
            );
        }
        assert!(
            cli()
                .no_binary_name(true)
                .try_get_matches_from(["path", "provision", "/p"])
                .is_err(),
            "--server is required"
        );
    }

    #[test]
    fn cli_accepts_config_path() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from(["--config", "config/config.toml"])
            .unwrap();

        assert_eq!(
            matches.get_one::<PathBuf>("config"),
            Some(&PathBuf::from("config/config.toml"))
        );
    }

    #[test]
    fn cli_accepts_profile() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "--config",
                "config/config.toml",
                "--profile",
                "prod",
                "config",
                "validate",
            ])
            .unwrap();

        assert_eq!(
            matches.get_one::<String>("profile").map(String::as_str),
            Some("prod")
        );
    }

    #[test]
    fn cli_accepts_service_http_options() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "--config",
                "config/config.toml",
                "service",
                "http",
                "--host",
                "0.0.0.0",
                "-p",
                "9000",
            ])
            .unwrap();
        let Some(("service", service_args)) = matches.subcommand() else {
            panic!("service subcommand should parse");
        };
        let Some(("http", http_args)) = service_args.subcommand() else {
            panic!("http subcommand should parse");
        };

        assert_eq!(http_args.get_one::<String>("host").unwrap(), "0.0.0.0");
        assert_eq!(http_args.get_one::<u16>("port"), Some(&9000));
    }

    #[test]
    fn cli_rejects_removed_chat_migrate_command() {
        assert!(
            cli()
                .no_binary_name(true)
                .try_get_matches_from(["chat-migrate"])
                .is_err()
        );
    }

    #[test]
    fn cli_accepts_supported_config_secret_ref() {
        let matches = cli()
            .no_binary_name(true)
            .try_get_matches_from([
                "config",
                "secret",
                "ref",
                "redis.url",
                "--vault-path",
                "config/prod/redis/url",
            ])
            .unwrap();
        let Some(("config", config_args)) = matches.subcommand() else {
            panic!("config subcommand should parse");
        };
        let Some(("secret", secret_args)) = config_args.subcommand() else {
            panic!("secret subcommand should parse");
        };
        let Some(("ref", ref_args)) = secret_args.subcommand() else {
            panic!("secret ref subcommand should parse");
        };

        assert_eq!(ref_args.get_one::<String>("name").unwrap(), "redis.url");
    }

    #[test]
    fn parse_loads_config_without_subcommand() {
        let _lock = env_lock();
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        std::fs::write(&config_path, config_init_template(temp_dir.path())).expect("write config");
        let config_path = config_path.to_string_lossy().to_string();

        parse(Some(vec!["--config", &config_path])).unwrap();
    }

    #[test]
    fn config_validate_reports_bad_env_type_without_cli_preload() {
        let lock = env_lock();
        let _print_std = EnvVarGuard::set(&lock, "MEGA_LOG__PRINT_STD", "not_bool_secret");
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        std::fs::write(&config_path, config_init_template(temp_dir.path())).expect("write config");
        let config_path = config_path.to_string_lossy().to_string();

        let err = parse(Some(vec!["--config", &config_path, "config", "validate"]))
            .expect_err("bad env override should fail in config validate");
        let message = err.to_string();

        assert!(message.contains("MEGA_LOG__PRINT_STD"));
        assert!(message.contains("log.print_std"));
        assert!(message.contains("value is redacted"));
        assert!(message.contains("remove the override"));
        assert!(!message.contains("not_bool_secret"));
    }

    #[test]
    fn k8s_readiness_log_format_reload_keeps_format() -> anyhow::Result<()> {
        for (initial, requested) in [("text", "json"), ("json", "text")] {
            let dir = tempfile::tempdir()?;
            let first = dir.path().join("stdout");
            let second = dir.path().join("file");
            let stdout = Arc::new(std::fs::File::create(&first)?);
            let file = Arc::new(std::fs::File::create(&second)?);
            let mut config = LogConfig {
                format: initial.to_owned(),
                with_ansi: false,
                ..LogConfig::default()
            };
            let (subscriber, reload) = reloadable_log(&config, move |log| {
                BoxMakeWriter::new(if log.print_std {
                    stdout.clone()
                } else {
                    file.clone()
                })
            });
            tracing::subscriber::with_default(subscriber, || -> MegaResult {
                let _span = tracing::info_span!("request", id = 7).entered();
                tracing::info!("before");
                tracing::debug!("filtered");
                config.format = requested.to_owned();
                config.level = "debug".to_owned();
                config.print_std = false;
                config.with_ansi = true;
                reload(&config)?;
                tracing::debug!("after");
                Ok(())
            })?;
            for (path, message) in [(first, "before"), (second, "after")] {
                let output = std::fs::read_to_string(path)?;
                assert_eq!(output.lines().count(), 1);
                assert!(!output.contains('\x1b'));
                if initial == "json" {
                    let event: serde_json::Value = serde_json::from_str(&output)?;
                    assert_eq!(event["fields"]["message"], message);
                    assert_eq!(event["span"]["id"], 7);
                } else {
                    assert!(output.contains("request") && output.contains(message));
                    assert!(!output.starts_with('{'));
                }
            }
        }
        Ok(())
    }

    /// FIX-03: file logs must never carry ANSI escapes — they break grep-based
    /// processing of the structured fields (would-deny records among them).
    #[test]
    fn fix03_ansi_is_only_enabled_for_stdout_logs() {
        let mut config = LogConfig {
            print_std: true,
            with_ansi: true,
            ..LogConfig::default()
        };
        assert!(ansi_enabled(&config), "a terminal may have colors");

        config.print_std = false;
        assert!(
            !ansi_enabled(&config),
            "the rotating log files must stay plain even with with_ansi = true"
        );

        config.with_ansi = false;
        config.print_std = true;
        assert!(!ansi_enabled(&config), "with_ansi = false disables them");
    }
}
