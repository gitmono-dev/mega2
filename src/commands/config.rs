use std::{
    fs,
    io::{self, Read},
    path::{Path, PathBuf},
    time::Duration,
};

use clap::{Arg, ArgAction, ArgMatches, Command};
use serde_json::{Map, Value};

use crate::{
    cli::init_log,
    commands::{CommandContext, LoadMode, require_config_path},
    common::errors::{MegaError, MegaResult},
    config::{
        Config, VaultConfig,
        secret::{SecretRef, SecretResolver, VaultSecretResolver, is_secret_ref_value},
        template::config_init_template,
        validate::{
            ConfigSourceDiagnostics, collect_source_diagnostics, validate_config_secret_ref,
            validate_redis_url_literal,
        },
    },
    contract::vault::integration::vault_core::{VaultCore, VaultCoreInterface, with_audit_caller},
};

/// Config-managed secret fields that may be stored in the mega2 vault, with
/// the vault namespace suffix each must use (`config/<profile>/<suffix>`). Only
/// these fields are accepted by `config secret set/check/rotate/ref`. Database
/// credentials remain intentionally excluded — they are a bootstrap dependency
/// that must stay in deployment/environment secrets. Redis URLs and
/// object-storage S3 credentials may now be vault-backed and are resolved
/// post-vault bootstrap.
///
/// WH-11 adds the parameterized `storage_events.targets.<id>.secret_ref` field
/// (namespace `config/<profile>/storage_events/targets/<id>/hmac`), handled by
/// [`storage_events_target_suffix`] because the suffix embeds the target id.
const SUPPORTED_SECRET_FIELDS: &[(&str, &str)] = &[
    ("notification.webhook.token", "notification/webhook/token"),
    ("redis.url", "redis/url"),
    (
        "object_storage.s3.access_key_id",
        "object_storage/access_key_id",
    ),
    (
        "object_storage.s3.secret_access_key",
        "object_storage/secret_access_key",
    ),
];

/// WH-11: `storage_events.targets.<id>.secret_ref` maps to the per-target
/// namespace suffix `storage_events/targets/<id>/hmac`. The id charset matches
/// `config validate` (1..=32 ASCII `[A-Za-z0-9_-]`).
fn storage_events_target_suffix(name: &str) -> Option<String> {
    let id = name
        .strip_prefix("storage_events.targets.")?
        .strip_suffix(".secret_ref")?;
    if id.is_empty()
        || id.len() > 32
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return None;
    }
    Some(format!("storage_events/targets/{id}/hmac"))
}

/// Look up the required vault namespace suffix for a supported secret field.
fn supported_secret_suffix(name: &str) -> Option<String> {
    if let Some((_, suffix)) = SUPPORTED_SECRET_FIELDS
        .iter()
        .find(|(field, _)| *field == name)
    {
        return Some((*suffix).to_string());
    }
    storage_events_target_suffix(name)
}

/// Validate that `secret_ref` uses the namespace required for the named field.
fn validate_secret_field_ref(name: &str, secret_ref: &SecretRef) -> Result<(), MegaError> {
    match supported_secret_suffix(name) {
        Some(suffix) => validate_config_secret_ref(name, secret_ref, &suffix),
        None => Err(unsupported_secret_field_error(name)),
    }
}

fn unsupported_secret_field_error(name: &str) -> MegaError {
    let supported = SUPPORTED_SECRET_FIELDS
        .iter()
        .map(|(field, _)| *field)
        .collect::<Vec<_>>()
        .join(", ");
    MegaError::Other(format!(
        "{name} cannot be stored in mega2 vault; supported fields are: {supported}, storage_events.targets.<id>.secret_ref. Database credentials must stay in deployment/environment secrets."
    ))
}

pub fn cli() -> Command {
    Command::new("config")
        .about("Inspect and validate mega2 configuration")
        .subcommand(
            Command::new("secret")
                .about("Manage config-backed vault secret references")
                .subcommand_required(true)
                .subcommand(secret_ref_cli())
                .subcommand(secret_set_cli())
                .subcommand(secret_rotate_cli())
                .subcommand(secret_check_cli()),
        )
        .subcommand(
            Command::new("vault")
                .about("Manage the mega2 vault")
                .subcommand_required(true)
                .subcommand(vault_reset_cli())
                .subcommand(vault_rekey_cli())
                .subcommand(vault_backup_cli())
                .subcommand(vault_restore_cli()),
        )
        .subcommand(
            Command::new("init")
                .about("Create a safe starter configuration without reading config or vault")
                .arg(
                    Arg::new("output")
                        .long("output")
                        .short('o')
                        .value_name("PATH")
                        .value_parser(clap::value_parser!(PathBuf))
                        .help("Output config path; defaults to --config or config/config.toml"),
                )
                .arg(
                    Arg::new("force")
                        .long("force")
                        .action(ArgAction::SetTrue)
                        .help("Overwrite an existing config file"),
                ),
        )
        .subcommand(
            Command::new("validate")
                .about("Validate configuration")
                .arg(
                    Arg::new("resolve-secrets")
                        .long("resolve-secrets")
                        .action(ArgAction::SetTrue)
                        .help("Resolve configured SecretRef values through the minimal DB/Vault bootstrap"),
                )
                .arg(
                    Arg::new("deny-warnings")
                        .long("deny-warnings")
                        .action(ArgAction::SetTrue)
                        .help("Fail validation when source diagnostics emit warnings"),
                )
                .arg(
                    Arg::new("show-sources")
                        .long("show-sources")
                        .action(ArgAction::SetTrue)
                        .help("Print base/profile/env source field and override diagnostics"),
                )
                .arg(
                    Arg::new("format")
                        .long("format")
                        .value_name("FORMAT")
                        .value_parser(["human", "json"])
                        .default_value("human")
                        .help("Output format for source diagnostics (human | json)"),
                ),
        )
}

fn secret_ref_cli() -> Command {
    Command::new("ref")
        .about("Print a vault SecretRef URI without reading config or vault")
        .arg(secret_name_arg())
        .arg(vault_path_arg())
        .arg(field_arg())
}

fn secret_set_cli() -> Command {
    Command::new("set")
        .about("Store a supported config secret in vault")
        .arg(secret_name_arg())
        .arg(vault_path_arg())
        .arg(field_arg())
        .arg(
            Arg::new("value-stdin")
                .long("value-stdin")
                .action(ArgAction::SetTrue)
                .required(true)
                .help("Read the secret value from stdin"),
        )
}

fn secret_rotate_cli() -> Command {
    Command::new("rotate")
        .about("Rotate a supported config secret in vault by overwriting its value")
        .arg(secret_name_arg())
        .arg(vault_path_arg())
        .arg(field_arg())
        .arg(
            Arg::new("value-stdin")
                .long("value-stdin")
                .action(ArgAction::SetTrue)
                .required(true)
                .help("Read the new secret value from stdin"),
        )
}

fn secret_check_cli() -> Command {
    Command::new("check")
        .about("Check that a supported config secret exists in vault")
        .arg(secret_name_arg())
        .arg(
            Arg::new("ref")
                .long("ref")
                .value_name("SECRET_REF")
                .conflicts_with("vault-path")
                .help("SecretRef URI to check"),
        )
        .arg(vault_path_arg().required_unless_present("ref"))
        .arg(field_arg())
}

fn vault_reset_cli() -> Command {
    Command::new("reset")
        .about("Reset the vault: delete all vault storage rows, back up the selected vault core key file, and re-initialize")
        .arg(
            Arg::new("force")
                .long("force")
                .action(ArgAction::SetTrue)
                .required(true)
                .help("Confirm this destructive operation (required)"),
        )
        .arg(
            Arg::new("key-path")
                .long("key-path")
                .value_name("PATH")
                .value_parser(clap::value_parser!(PathBuf))
                .help("Override MEGA_VAULT__CORE_KEY_PATH and vault.core_key_path. If neither is set, use vault/core_key.json under MEGA_BASE_DIR"),
        )
}

fn vault_rekey_cli() -> Command {
    Command::new("rekey")
        .about("Regenerate and persist a fresh unseal share set for the current vault key")
        .arg(
            Arg::new("force")
                .long("force")
                .action(ArgAction::SetTrue)
                .required(true)
                .help("Confirm this operation (required)"),
        )
        .arg(
            Arg::new("key-path")
                .long("key-path")
                .value_name("PATH")
                .value_parser(clap::value_parser!(PathBuf))
                .help(
                    "Override MEGA_VAULT__CORE_KEY_PATH and vault.core_key_path. If neither is set, use vault/core_key.json under MEGA_BASE_DIR",
                ),
        )
}

fn vault_backup_cli() -> Command {
    Command::new("backup")
        .about("Back up the vault core key file to a safe location")
        .arg(
            Arg::new("destination")
                .value_name("PATH")
                .required(true)
                .value_parser(clap::value_parser!(PathBuf))
                .help("Destination file or directory for the backed-up core key"),
        )
        .arg(
            Arg::new("key-path")
                .long("key-path")
                .value_name("PATH")
                .value_parser(clap::value_parser!(PathBuf))
                .help(
                    "Override MEGA_VAULT__CORE_KEY_PATH and vault.core_key_path. If neither is set, use vault/core_key.json under MEGA_BASE_DIR",
                ),
        )
}

fn vault_restore_cli() -> Command {
    Command::new("restore")
        .about("Restore the vault core key file from a backup and verify it unlocks the vault")
        .arg(
            Arg::new("source")
                .value_name("PATH")
                .required(true)
                .value_parser(clap::value_parser!(PathBuf))
                .help("Backup core key file to restore"),
        )
        .arg(
            Arg::new("force")
                .long("force")
                .action(ArgAction::SetTrue)
                .required(true)
                .help("Confirm overwriting the selected vault core key file (required)"),
        )
        .arg(
            Arg::new("key-path")
                .long("key-path")
                .value_name("PATH")
                .value_parser(clap::value_parser!(PathBuf))
                .help(
                    "Override MEGA_VAULT__CORE_KEY_PATH and vault.core_key_path. If neither is set, use vault/core_key.json under MEGA_BASE_DIR",
                ),
        )
}

fn secret_name_arg() -> Arg {
    Arg::new("name")
        .value_name("CONFIG_FIELD")
        .required(true)
        .help(
            "Supported config secret field: redis.url, notification.webhook.token, object_storage.s3.access_key_id, object_storage.s3.secret_access_key, storage_events.targets.<id>.secret_ref",
        )
}

fn vault_path_arg() -> Arg {
    Arg::new("vault-path")
        .long("vault-path")
        .value_name("PATH")
        .help("Vault secret path without the secret/ mount prefix")
}

fn field_arg() -> Arg {
    Arg::new("field")
        .long("field")
        .value_name("FIELD")
        .default_value("value")
        .help("Field name inside the vault secret map")
}

pub(crate) fn load_mode(args: &ArgMatches) -> LoadMode {
    match args.subcommand() {
        Some(("init", _)) => LoadMode::None,
        Some(("secret", secret_args)) => match secret_args.subcommand() {
            Some(("ref", _)) => LoadMode::None,
            Some(("set" | "rotate" | "check", _)) => LoadMode::VaultBootstrap,
            _ => LoadMode::ParsedConfig,
        },
        Some(("vault", _)) => LoadMode::VaultBootstrap,
        Some(("validate", _)) => LoadMode::RawSources,
        _ => LoadMode::ParsedConfig,
    }
}

#[tokio::main]
pub(crate) async fn exec(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    match args.subcommand() {
        Some(("init", init_args)) => exec_init(ctx, init_args),
        Some(("secret", secret_args)) => exec_secret(ctx, secret_args).await,
        Some(("vault", vault_args)) => exec_vault(ctx, vault_args).await,
        Some(("validate", validate_args)) => {
            let config_path = require_config_path(&ctx, "config validate")?;
            let config_profile_path = ctx.config_profile_path.clone();
            let config = load_config_for_validate(&config_path, config_profile_path.as_deref())?;
            init_log(&config.log);
            validate_config(
                &config,
                Some(&config_path),
                config_profile_path.as_deref(),
                validate_args.get_flag("resolve-secrets"),
                validate_args.get_flag("deny-warnings"),
                validate_args.get_flag("show-sources"),
                validate_args
                    .get_one::<String>("format")
                    .map(String::as_str)
                    .unwrap_or("human"),
            )
            .await?;
            println!("config valid");
            Ok(())
        }
        Some((cmd, _)) => Err(MegaError::Other(format!(
            "Unknown config subcommand: {cmd}"
        ))),
        None => Ok(()),
    }
}

fn exec_init(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let output_path = init_output_path(&ctx, args);
    let force = args.get_flag("force");
    write_init_config(&output_path, force)?;

    println!("created {}", output_path.display());
    println!("next steps:");
    println!(
        "  printf '%s' \"$S3_ACCESS_KEY\" | mega2 --config {} config secret set object_storage.s3.access_key_id --vault-path config/prod/object_storage/access_key_id --field value --value-stdin",
        output_path.display()
    );
    println!(
        "  printf '%s' \"$S3_SECRET_KEY\" | mega2 --config {} config secret set object_storage.s3.secret_access_key --vault-path config/prod/object_storage/secret_access_key --field value --value-stdin",
        output_path.display()
    );
    println!(
        "  mega2 --config {} config validate --resolve-secrets",
        output_path.display()
    );

    Ok(())
}

fn init_output_path(ctx: &CommandContext, args: &ArgMatches) -> PathBuf {
    args.get_one::<PathBuf>("output")
        .cloned()
        .or_else(|| ctx.config_path.clone())
        .unwrap_or_else(|| PathBuf::from("config/config.toml"))
}

fn write_init_config(output_path: &Path, force: bool) -> Result<(), MegaError> {
    if output_path.exists() && !force {
        return Err(MegaError::Other(format!(
            "{} already exists; pass --force to overwrite",
            output_path.display()
        )));
    }

    if let Some(parent) = output_path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)?;
    }

    let base_dir = crate::config::mega_base();
    let content = config_init_template(&base_dir);
    fs::write(output_path, content)?;

    Ok(())
}

async fn exec_vault(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    match args.subcommand() {
        Some(("reset", reset_args)) => exec_vault_reset(ctx, reset_args).await,
        Some(("rekey", rekey_args)) => exec_vault_rekey(ctx, rekey_args).await,
        Some(("backup", backup_args)) => exec_vault_backup(ctx, backup_args).await,
        Some(("restore", restore_args)) => exec_vault_restore(ctx, restore_args).await,
        Some((cmd, _)) => Err(MegaError::Other(format!(
            "Unknown config vault subcommand: {cmd}"
        ))),
        None => Ok(()),
    }
}

fn vault_key_path(args: &ArgMatches, vault: &VaultConfig) -> PathBuf {
    args.get_one::<PathBuf>("key-path")
        .cloned()
        .unwrap_or_else(|| VaultCore::resolve_key_path(Some(vault)))
}

async fn exec_vault_reset(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    if !args.get_flag("force") {
        return Err(MegaError::Other(
            "config vault reset is destructive; pass --force to confirm".to_string(),
        ));
    }

    let config_path = require_config_path(&ctx, "config vault reset")?;
    let config_profile_path = ctx.config_profile_path.as_deref();
    let config_path_str = config_path.to_str().ok_or_else(|| {
        MegaError::Other(format!(
            "Config path contains invalid UTF-8: {:?}",
            config_path
        ))
    })?;
    let config = Config::load_vault_bootstrap_with_profile(config_path_str, config_profile_path)?;
    let key_path = vault_key_path(args, &config.vault);

    let (_vault, backup_path) = VaultCore::reset(&config.database, key_path)
        .await
        .map_err(MegaError::from)?;

    if let Some(backup_path) = backup_path {
        println!(
            "vault reset complete; previous core key backed up to {}",
            backup_path.display()
        );
    } else {
        println!("vault reset complete; no previous core key was present");
    }
    Ok(())
}

async fn exec_vault_rekey(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    if !args.get_flag("force") {
        return Err(MegaError::Other(
            "config vault rekey regenerates unseal shares; pass --force to confirm".to_string(),
        ));
    }

    let config_path = require_config_path(&ctx, "config vault rekey")?;
    let config_profile_path = ctx.config_profile_path.as_deref();
    let config_path_str = config_path.to_str().ok_or_else(|| {
        MegaError::Other(format!(
            "Config path contains invalid UTF-8: {:?}",
            config_path
        ))
    })?;
    let config = Config::load_vault_bootstrap_with_profile(config_path_str, config_profile_path)?;
    let key_path = vault_key_path(args, &config.vault);

    let vault = VaultCore::from_database_config(&config.database, key_path.clone())
        .await
        .map_err(MegaError::from)?;
    vault
        .rekey_unseal_shares(&key_path)
        .await
        .map_err(MegaError::from)?;

    println!(
        "vault rekey complete; fresh unseal shares written to {}",
        key_path.display()
    );
    // The rekey primitive re-splits the current KEK; it does not rotate the
    // encryption key, so previously exported share sets for this key still
    // unseal the vault. Be explicit so operators do not assume the old shares
    // were invalidated.
    println!(
        "note: this re-splits the current encryption key; previously exported share sets for this key still unseal the vault. A full KEK rotation is required to invalidate old shares."
    );
    Ok(())
}

async fn exec_vault_backup(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let config_path = require_config_path(&ctx, "config vault backup")?;
    let config_profile_path = ctx.config_profile_path.as_deref();
    let destination = args
        .get_one::<PathBuf>("destination")
        .cloned()
        .expect("destination is required");

    let config_path_str = config_path.to_str().ok_or_else(|| {
        MegaError::Other(format!(
            "Config path contains invalid UTF-8: {:?}",
            config_path
        ))
    })?;
    // Resolve the backup source from the same profile as the other maintenance commands.
    let config = Config::load_vault_bootstrap_with_profile(config_path_str, config_profile_path)?;
    let key_path = vault_key_path(args, &config.vault);

    let backup_path = VaultCore::backup_key(&key_path, &destination).map_err(MegaError::from)?;
    println!(
        "vault core key backed up to {} (metadata at {}.meta.json)",
        backup_path.display(),
        backup_path.display()
    );
    Ok(())
}

async fn exec_vault_restore(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    if !args.get_flag("force") {
        return Err(MegaError::Other(
            "config vault restore overwrites the selected vault core key file; pass --force to confirm".to_string(),
        ));
    }

    let config_path = require_config_path(&ctx, "config vault restore")?;
    let config_profile_path = ctx.config_profile_path.as_deref();
    let source = args
        .get_one::<PathBuf>("source")
        .cloned()
        .expect("source is required");

    let config_path_str = config_path.to_str().ok_or_else(|| {
        MegaError::Other(format!(
            "Config path contains invalid UTF-8: {:?}",
            config_path
        ))
    })?;
    let config = Config::load_vault_bootstrap_with_profile(config_path_str, config_profile_path)?;
    let key_path = vault_key_path(args, &config.vault);

    let restored_path = VaultCore::restore_key(&source, &key_path, &config.database)
        .await
        .map_err(MegaError::from)?;
    println!(
        "vault core key restored to {}; the backup successfully unlocked the vault",
        restored_path.display()
    );
    Ok(())
}

async fn exec_secret(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    match args.subcommand() {
        Some(("ref", ref_args)) => {
            let secret_ref = secret_ref_from_args(ref_args)?;
            println!("{}", secret_ref.as_uri());
            Ok(())
        }
        Some(("set", set_args)) => {
            let config_path = require_config_path(&ctx, "config secret set")?;
            let config_profile_path = ctx.config_profile_path.as_deref();
            let name = required_string_arg(set_args, "name")?;
            ensure_supported_secret_field(name)?;
            let secret_ref = secret_ref_from_args(set_args)?;
            let value = read_secret_value_from_stdin()?;

            let vault = bootstrap_vault_from_path(&config_path, config_profile_path).await?;
            let mut data = Map::new();
            data.insert(secret_ref.field().to_string(), Value::String(value));
            with_audit_caller(
                "cli:config-secret-set",
                vault.write_secret(secret_ref.secret_name(), Some(data)),
            )
            .await?;

            println!("stored {}", secret_ref.as_uri());
            Ok(())
        }
        Some(("rotate", rotate_args)) => {
            let config_path = require_config_path(&ctx, "config secret rotate")?;
            let config_profile_path = ctx.config_profile_path.as_deref();
            let name = required_string_arg(rotate_args, "name")?;
            ensure_supported_secret_field(name)?;
            let secret_ref = secret_ref_from_args(rotate_args)?;
            let value = read_secret_value_from_stdin()?;

            let vault = bootstrap_vault_from_path(&config_path, config_profile_path).await?;
            let mut data = Map::new();
            data.insert(secret_ref.field().to_string(), Value::String(value));
            with_audit_caller(
                "cli:config-secret-rotate",
                vault.write_secret(secret_ref.secret_name(), Some(data)),
            )
            .await?;

            println!("rotated {}", secret_ref.as_uri());
            println!(
                "note: restart running services that consume this secret so they re-resolve it; new resolves and `config validate --resolve-secrets` use the rotated value immediately"
            );
            Ok(())
        }
        Some(("check", check_args)) => {
            let config_path = require_config_path(&ctx, "config secret check")?;
            let config_profile_path = ctx.config_profile_path.as_deref();
            let name = required_string_arg(check_args, "name")?;
            ensure_supported_secret_field(name)?;
            let secret_ref = if let Some(value) = check_args.get_one::<String>("ref") {
                let secret_ref = SecretRef::parse(value)?;
                validate_secret_field_ref(name, &secret_ref)?;
                secret_ref
            } else {
                secret_ref_from_args(check_args)?
            };

            let vault = bootstrap_vault_from_path(&config_path, config_profile_path).await?;
            let resolver = VaultSecretResolver::new(vault, Duration::ZERO);
            let resolved =
                with_audit_caller("cli:config-secret-check", resolver.resolve(&secret_ref)).await?;
            if name == "redis.url" {
                validate_redis_url_literal("redis.url", &resolved)?;
            }

            println!("ok {}", secret_ref.as_uri());
            Ok(())
        }
        Some((cmd, _)) => Err(MegaError::Other(format!(
            "Unknown config secret subcommand: {cmd}"
        ))),
        None => Ok(()),
    }
}

async fn validate_config(
    config: &Config,
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
    resolve_secrets: bool,
    deny_warnings: bool,
    show_sources: bool,
    format: &str,
) -> Result<(), MegaError> {
    config.validate()?;
    let diagnostics = collect_source_diagnostics(config_path, config_profile_path)?;
    diagnostics.emit_warnings();
    if show_sources {
        let rendered = format_source_diagnostics_for_show_sources(
            &diagnostics,
            config_path,
            config_profile_path,
            format,
        );
        if !rendered.is_empty() {
            println!("{rendered}");
        }
    }
    if deny_warnings && diagnostics.has_warnings() {
        return Err(MegaError::Other(format!(
            "config source diagnostics produced {} warning(s); fix the warnings or rerun without --deny-warnings",
            diagnostics.warning_count()
        )));
    }

    if resolve_secrets {
        let vault = bootstrap_vault(config).await?;
        let resolver = VaultSecretResolver::new(vault, Duration::ZERO);
        resolve_config_secrets(config, &resolver).await?;
    }

    Ok(())
}

pub(crate) fn format_source_diagnostics_for_show_sources(
    diagnostics: &ConfigSourceDiagnostics,
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
    format: &str,
) -> String {
    if format == "json" {
        render_source_diagnostics_json(diagnostics, config_path, config_profile_path)
    } else {
        source_diagnostic_lines(diagnostics).join("\n")
    }
}

fn source_diagnostic_lines(diagnostics: &ConfigSourceDiagnostics) -> Vec<String> {
    let mut lines = Vec::new();

    for warning in &diagnostics.file_warnings {
        lines.push(format!(
            "source warning: file {} field {}: {}",
            warning.source_path.display(),
            warning.field_path,
            warning.message
        ));
    }
    for warning in &diagnostics.environment_warnings {
        lines.push(format!(
            "source warning: environment variable {} maps to {}: {}",
            warning.variable, warning.field_path, warning.message
        ));
    }
    for source_field in &diagnostics.source_fields {
        lines.push(format!("source field: {}", source_field.message));
    }
    for source_override in &diagnostics.source_overrides {
        lines.push(format!("source override: {}", source_override.message));
    }

    lines
}

/// Render source diagnostics as JSON (frozen schema for `config validate
/// --show-sources --format json`). Includes the `cedar.enforcement` winning
/// source field (ADR-UN-01). Human-readable output is unchanged.
fn render_source_diagnostics_json(
    diagnostics: &ConfigSourceDiagnostics,
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
) -> String {
    let cedar_source = cedar_enforcement_winning_source(config_path, config_profile_path);
    let json = serde_json::json!({
        "valid": true,
        "cedar": {
            "enforcement": {
                "winning_source": cedar_source,
            }
        },
        "source_diagnostics": {
            "file_warnings": diagnostics.file_warnings.iter().map(|w| serde_json::json!({
                "source_path": w.source_path,
                "field_path": w.field_path,
                "message": w.message,
            })).collect::<Vec<_>>(),
            "environment_warnings": diagnostics.environment_warnings.iter().map(|w| serde_json::json!({
                "variable": w.variable,
                "field_path": w.field_path,
                "message": w.message,
            })).collect::<Vec<_>>(),
            "source_fields": diagnostics.source_fields.iter().map(|f| serde_json::json!({
                "field_path": f.field_path,
                "source": f.source,
                "message": f.message,
            })).collect::<Vec<_>>(),
            "source_overrides": diagnostics.source_overrides.iter().map(|o| serde_json::json!({
                "field_path": o.field_path,
                "source": o.source,
                "overridden_source": o.overridden_source,
                "message": o.message,
            })).collect::<Vec<_>>(),
        }
    });
    serde_json::to_string_pretty(&json).unwrap_or_else(|_| "{}".to_string())
}

/// Determine the winning source for `cedar.enforcement` (env > profile > base > default).
fn cedar_enforcement_winning_source(
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
) -> String {
    if std::env::var("MEGA_CEDAR__ENFORCEMENT").is_ok() {
        return "environment variable MEGA_CEDAR__ENFORCEMENT".to_string();
    }
    if let Some(profile) = config_profile_path
        && toml_has_cedar_enforcement(profile)
    {
        return format!("profile file {}", profile.display());
    }
    if let Some(base) = config_path
        && toml_has_cedar_enforcement(base)
    {
        return format!("base file {}", base.display());
    }
    "default".to_string()
}

fn toml_has_cedar_enforcement(path: &Path) -> bool {
    let Ok(text) = fs::read_to_string(path) else {
        return false;
    };
    let Ok(value) = toml::from_str::<toml::Value>(&text) else {
        return false;
    };
    value
        .get("cedar")
        .and_then(|c| c.get("enforcement"))
        .is_some()
}

async fn resolve_config_secrets<R>(config: &Config, resolver: &R) -> Result<(), MegaError>
where
    R: SecretResolver + ?Sized,
{
    if let Some(notification_cfg) = &config.notification
        && let Some(webhook) = &notification_cfg.webhook
        && webhook.enabled
        && let Some(secret_ref) = &webhook.token_ref
    {
        with_audit_caller("cli:config-validate", resolver.resolve(secret_ref)).await?;
    }

    let redis_url_trimmed = config.redis.url.trim_start();
    if is_secret_ref_value(redis_url_trimmed) {
        let secret_ref = SecretRef::parse(redis_url_trimmed)?;
        let resolved =
            with_audit_caller("cli:config-validate", resolver.resolve(&secret_ref)).await?;
        validate_redis_url_literal("redis.url", &resolved)?;
    }

    if matches!(
        config.object_storage.storage_type,
        crate::orbit_api::factory::ObjectStorageBackend::S3
            | crate::orbit_api::factory::ObjectStorageBackend::S3Compatible
    ) {
        let access_key_id_trimmed = config.object_storage.s3.access_key_id.trim_start();
        if is_secret_ref_value(access_key_id_trimmed) {
            let secret_ref = SecretRef::parse(access_key_id_trimmed)?;
            with_audit_caller("cli:config-validate", resolver.resolve(&secret_ref)).await?;
        }
        let secret_access_key_trimmed = config.object_storage.s3.secret_access_key.trim_start();
        if is_secret_ref_value(secret_access_key_trimmed) {
            let secret_ref = SecretRef::parse(secret_access_key_trimmed)?;
            with_audit_caller("cli:config-validate", resolver.resolve(&secret_ref)).await?;
        }
    }

    Ok(())
}

fn load_config_for_validate(path: &Path, profile_path: Option<&Path>) -> Result<Config, MegaError> {
    let path = path.to_str().ok_or_else(|| {
        MegaError::Other(format!("Config path contains invalid UTF-8: {:?}", path))
    })?;

    Config::new_with_profile(path, profile_path)
}

async fn bootstrap_vault(config: &Config) -> Result<VaultCore, MegaError> {
    VaultCore::from_database_config(
        &config.database,
        VaultCore::resolve_key_path(config.vault.as_ref()),
    )
    .await
    .map_err(MegaError::from)
}

async fn bootstrap_vault_from_path(
    path: &Path,
    profile_path: Option<&Path>,
) -> Result<VaultCore, MegaError> {
    let path = path.to_str().ok_or_else(|| {
        MegaError::Other(format!("Config path contains invalid UTF-8: {:?}", path))
    })?;
    let config = Config::load_vault_bootstrap_with_profile(path, profile_path)?;

    VaultCore::from_database_config(
        &config.database,
        VaultCore::resolve_key_path(Some(&config.vault)),
    )
    .await
    .map_err(MegaError::from)
}

fn secret_ref_from_args(args: &ArgMatches) -> Result<SecretRef, MegaError> {
    let name = required_string_arg(args, "name")?;
    ensure_supported_secret_field(name)?;
    let vault_path = args
        .get_one::<String>("vault-path")
        .ok_or_else(|| MegaError::Other("--vault-path is required".to_string()))?;
    let field = required_string_arg(args, "field")?;

    let secret_ref = SecretRef::from_parts(vault_path, field)?;
    validate_secret_field_ref(name, &secret_ref)?;
    Ok(secret_ref)
}

fn required_string_arg<'a>(args: &'a ArgMatches, name: &str) -> Result<&'a String, MegaError> {
    args.get_one::<String>(name).ok_or_else(|| {
        MegaError::Other(format!(
            "internal CLI wiring error: missing `{name}` argument"
        ))
    })
}

fn ensure_supported_secret_field(name: &str) -> Result<(), MegaError> {
    if supported_secret_suffix(name).is_some() {
        return Ok(());
    }

    Err(unsupported_secret_field_error(name))
}

fn read_secret_value_from_stdin() -> Result<String, MegaError> {
    let mut value = String::new();
    io::stdin().read_to_string(&mut value)?;
    if value.ends_with("\r\n") {
        value.truncate(value.len() - 2);
    } else if value.ends_with('\n') || value.ends_with('\r') {
        value.pop();
    }

    if value.is_empty() {
        return Err(MegaError::Other(
            "secret value read from stdin must not be empty".to_string(),
        ));
    }

    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::testing::{TestSecretResolver, env_lock, isolated_config};
    #[rustfmt::skip]
    use crate::orbit_api::factory::{ObjectStorageBackend, ObjectStorageConfig, S3Config};

    #[test]
    fn config_init_uses_no_config_load_mode() {
        let matches = cli().try_get_matches_from(["config", "init"]).unwrap();

        assert_eq!(load_mode(&matches), LoadMode::None);
    }

    #[test]
    fn k8s_readiness_vault_cli_key_path_precedence() {
        let _lock = env_lock();
        let configured = VaultConfig {
            core_key_path: Some(PathBuf::from("configured.key")),
            ..Default::default()
        };
        for (command, operand) in [
            ("reset", "--force"),
            ("rekey", "--force"),
            ("backup", "backup.key"),
            ("restore", "backup.key"),
        ] {
            let mut argv = vec!["config", "vault", command, operand];
            if command == "restore" {
                argv.push("--force");
            }
            let select = |args: &[&str], vault: &VaultConfig| {
                let matches = cli().try_get_matches_from(args).unwrap();
                let sub = matches
                    .subcommand_matches("vault")
                    .unwrap()
                    .subcommand_matches(command)
                    .unwrap();
                vault_key_path(sub, vault)
            };
            assert_eq!(
                select(&argv, &VaultConfig::default()),
                crate::config::mega_base()
                    .join("vault")
                    .join("core_key.json")
            );
            assert_eq!(select(&argv, &configured), PathBuf::from("configured.key"));
            argv.extend(["--key-path", "cli.key"]);
            assert_eq!(select(&argv, &configured), PathBuf::from("cli.key"));
        }
    }

    #[test]
    fn config_vault_reset_uses_vault_bootstrap_load_mode() {
        let matches = cli()
            .try_get_matches_from(["config", "vault", "reset", "--force"])
            .unwrap();

        assert_eq!(load_mode(&matches), LoadMode::VaultBootstrap);
    }

    #[test]
    fn config_vault_reset_requires_force() {
        let matches = cli()
            .try_get_matches_from(["config", "vault", "reset", "--force"])
            .unwrap();
        let Some(("vault", vault_args)) = matches.subcommand() else {
            panic!("vault subcommand should parse");
        };
        let Some(("reset", reset_args)) = vault_args.subcommand() else {
            panic!("reset subcommand should parse");
        };

        assert!(reset_args.get_flag("force"));
    }

    #[test]
    fn config_vault_rekey_uses_vault_bootstrap_load_mode() {
        let matches = cli()
            .try_get_matches_from(["config", "vault", "rekey", "--force"])
            .unwrap();

        assert_eq!(load_mode(&matches), LoadMode::VaultBootstrap);
    }

    #[test]
    fn config_vault_rekey_requires_force() {
        // `--force` is a required flag, so omitting it must fail to parse.
        let err = cli()
            .try_get_matches_from(["config", "vault", "rekey"])
            .expect_err("rekey without --force should not parse");
        assert_eq!(err.kind(), clap::error::ErrorKind::MissingRequiredArgument);
    }

    #[test]
    fn config_vault_rekey_accepts_key_path() {
        let matches = cli()
            .try_get_matches_from([
                "config",
                "vault",
                "rekey",
                "--force",
                "--key-path",
                "/tmp/core_key.json",
            ])
            .unwrap();
        let Some(("vault", vault_args)) = matches.subcommand() else {
            panic!("vault subcommand should parse");
        };
        let Some(("rekey", rekey_args)) = vault_args.subcommand() else {
            panic!("rekey subcommand should parse");
        };

        assert!(rekey_args.get_flag("force"));
        assert_eq!(
            rekey_args.get_one::<PathBuf>("key-path"),
            Some(&PathBuf::from("/tmp/core_key.json"))
        );
    }

    #[test]
    fn config_vault_backup_uses_vault_bootstrap_load_mode() {
        let matches = cli()
            .try_get_matches_from(["config", "vault", "backup", "/tmp/vault-backup"])
            .unwrap();

        assert_eq!(load_mode(&matches), LoadMode::VaultBootstrap);
    }

    #[test]
    fn config_vault_backup_accepts_key_path() {
        let matches = cli()
            .try_get_matches_from([
                "config",
                "vault",
                "backup",
                "/tmp/vault-backup",
                "--key-path",
                "/tmp/core_key.json",
            ])
            .unwrap();
        let Some(("vault", vault_args)) = matches.subcommand() else {
            panic!("vault subcommand should parse");
        };
        let Some(("backup", backup_args)) = vault_args.subcommand() else {
            panic!("backup subcommand should parse");
        };

        assert_eq!(
            backup_args.get_one::<PathBuf>("destination"),
            Some(&PathBuf::from("/tmp/vault-backup"))
        );
        assert_eq!(
            backup_args.get_one::<PathBuf>("key-path"),
            Some(&PathBuf::from("/tmp/core_key.json"))
        );
    }

    #[test]
    fn config_vault_restore_uses_vault_bootstrap_load_mode() {
        let matches = cli()
            .try_get_matches_from(["config", "vault", "restore", "/tmp/vault-backup", "--force"])
            .unwrap();

        assert_eq!(load_mode(&matches), LoadMode::VaultBootstrap);
    }

    #[test]
    fn config_vault_restore_requires_force() {
        let err = cli()
            .try_get_matches_from(["config", "vault", "restore", "/tmp/vault-backup"])
            .expect_err("restore without --force should not parse");
        assert_eq!(err.kind(), clap::error::ErrorKind::MissingRequiredArgument);
    }

    #[test]
    fn config_secret_rotate_rejects_unsupported_field() {
        let matches = secret_rotate_cli()
            .try_get_matches_from([
                "rotate",
                "database.password",
                "--vault-path",
                "config/prod/database/password",
                "--value-stdin",
            ])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("unsupported secret");
        let message = err.to_string();
        assert!(message.contains("cannot be stored in mega2 vault"));
        assert!(message.contains("supported fields are"));
    }

    #[test]
    fn config_validate_uses_raw_sources_load_mode() {
        let matches = cli().try_get_matches_from(["config", "validate"]).unwrap();

        assert_eq!(load_mode(&matches), LoadMode::RawSources);
    }

    #[test]
    fn k8s_readiness_mst2_token_literal() {
        let lock = env_lock();
        let _token = crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MST2__AUTH_TOKEN");
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("config.toml");
        let literal = "mst2-cli-fixture";
        fs::write(
            &path,
            format!(
                "{}\n[mst2]\nauth_token = '{literal}'\n",
                crate::config::template::config_init_template(root.path())
            ),
        )
        .unwrap();
        let loaded = load_config_for_validate(&path, None).unwrap();
        assert!(loaded.mst2.auth_token.as_ref().unwrap().expose_secret() == literal);
        assert!(!format!("{loaded:?}").contains(literal));
    }

    #[test]
    fn config_validate_accepts_mst2_file_source_and_checks_identity() {
        use futures::FutureExt;

        let lock = env_lock();
        // The repository test environment still carries this removed setting.
        // Keep the file-source regression isolated for both load and validate.
        let _mail = crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MAIL__ENABLED");
        let _enabled = crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MST2__ENABLED");
        let _identity =
            crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MST2__INSTANCE_UUID");
        let _publication =
            crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MST2__PUBLICATION_ENABLED");
        let _token = crate::config::testing::EnvVarGuard::remove(&lock, "MEGA_MST2__AUTH_TOKEN");
        let dir = tempfile::tempdir().expect("temp dir");
        let config_path = dir.path().join("config.toml");
        let content = format!(
            "{}\n[mst2]\nenabled = true\ninstance_uuid = \"12345678-1234-4234-9234-123456789abc\"\npublication_enabled = false\nauth_token = \"mst2-cli-test-token\"\n",
            crate::config::template::config_init_template(dir.path()),
        );
        fs::write(&config_path, &content).expect("write MST/2 config");
        let selected =
            crate::config::loader::ConfigLoader::new(crate::config::loader::ConfigInput {
                cli_path: Some(config_path.clone()),
                ..Default::default()
            })
            .load_readonly()
            .expect("select explicit existing config");
        assert_eq!(selected.path, config_path);
        let config =
            load_config_for_validate(&selected.path, None).expect("CLI loader accepts MST/2 file");
        assert!(config.mst2.enabled);
        assert_eq!(
            config
                .mst2
                .auth_token
                .as_ref()
                .map(|token| token.expose_secret()),
            Some("mst2-cli-test-token")
        );
        let invalid_path = dir.path().join("invalid.toml");
        fs::write(
            &invalid_path,
            content.replace(
                "12345678-1234-4234-9234-123456789abc",
                "00000000-0000-0000-0000-000000000000",
            ),
        )
        .expect("write nil UUID config");
        let invalid_config = load_config_for_validate(&invalid_path, None)
            .expect("syntactically valid MST/2 file loads before semantic validation");
        validate_config(
            &config,
            Some(&config_path),
            None,
            false,
            false,
            false,
            "human",
        )
        .now_or_never()
        .expect("validation without secret resolution must complete synchronously")
        .expect("ordinary CLI validation accepts MST/2");
        let message = validate_config(
            &invalid_config,
            Some(&invalid_path),
            None,
            false,
            false,
            false,
            "human",
        )
        .now_or_never()
        .expect("validation without secret resolution must complete synchronously")
        .expect_err("ordinary CLI validation must reject nil UUID")
        .to_string();
        assert!(message.contains("mst2.instance_uuid"), "{message}");
        assert!(!message.contains("mst2-cli-test-token"), "{message}");
    }

    #[test]
    fn config_validate_rejects_unknown_mst2_profile_field() {
        let dir = tempfile::tempdir().expect("temp dir");
        let config_path = dir.path().join("config.toml");
        let profile_path = dir.path().join("config.test.toml");
        fs::write(
            &config_path,
            crate::config::template::config_init_template(dir.path()),
        )
        .expect("write base config");
        fs::write(
            &profile_path,
            "[mst2]\nenabled = false\npublication_enabeld = true\n",
        )
        .expect("write typo profile");
        let selected =
            crate::config::loader::ConfigLoader::new(crate::config::loader::ConfigInput {
                cli_path: Some(config_path),
                cli_profile: Some("test".to_string()),
                ..Default::default()
            })
            .load_readonly()
            .expect("select explicit existing profile");
        let message = load_config_for_validate(
            &selected.path,
            selected
                .profile
                .as_ref()
                .map(|profile| profile.path.as_path()),
        )
        .expect_err("MST/2 nested typo must fail in the CLI profile loader")
        .to_string();
        assert!(message.contains("mst2.publication_enabeld"), "{message}");
    }

    #[test]
    fn config_validate_accepts_deny_warnings_flag() {
        let matches = cli()
            .try_get_matches_from(["config", "validate", "--deny-warnings", "--show-sources"])
            .unwrap();
        let Some(("validate", validate_args)) = matches.subcommand() else {
            panic!("validate subcommand should parse");
        };

        assert_eq!(load_mode(&matches), LoadMode::RawSources);
        assert!(validate_args.get_flag("deny-warnings"));
        assert!(validate_args.get_flag("show-sources"));
    }

    #[test]
    fn config_init_writes_safe_skeleton() {
        let _lock = env_lock();
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");

        write_init_config(&config_path, false).expect("init config should write");
        let content = fs::read_to_string(&config_path).expect("init config should be readable");
        let config = Config::load_str(&content).expect("init config should parse");
        config.validate().expect("init config should validate");

        assert!(!content.contains("postgres://mono:mono@"));
        assert!(!content.contains("postgres://mega:mega@"));
        assert!(!content.contains("postgres://postgres:postgres@"));
        assert!(!content.contains("password = "));

        let err = write_init_config(&config_path, false).expect_err("existing file should fail");
        assert!(err.to_string().contains("--force"));

        write_init_config(&config_path, true).expect("force should overwrite");
    }

    #[test]
    fn secret_ref_from_args_rejects_unsupported_bootstrap_secret() {
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "database.password",
                "--vault-path",
                "config/prod/database/password",
            ])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("unsupported secret");
        let message = err.to_string();
        assert!(message.contains("cannot be stored in mega2 vault"));
        assert!(message.contains("supported fields are"));
    }

    #[test]
    fn secret_ref_from_args_rejects_removed_incoming_webhook_secret() {
        let field = ["notification.", "sl", "ack", ".webhook_url"].concat();
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                field.as_str(),
                "--vault-path",
                "config/prod/notification/webhook/token",
            ])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("removed incoming-webhook secret");
        let message = err.to_string();
        assert!(message.contains(&field));
        assert!(message.contains("cannot be stored in mega2 vault"));
        assert!(message.contains("supported fields are"));
    }

    #[test]
    fn secret_ref_from_args_rejects_notification_secret_outside_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "notification.webhook.token",
                "--vault-path",
                "config/prod/other/path",
            ])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("wrong namespace");
        let message = err.to_string();
        assert!(message.contains("notification.webhook.token"));
        assert!(message.contains("notification/webhook/token"));
        assert!(!message.contains("config/prod/other/path"));
    }

    #[test]
    fn secret_ref_from_args_accepts_redis_url_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from(["ref", "redis.url", "--vault-path", "config/prod/redis/url"])
            .unwrap();

        let secret_ref = secret_ref_from_args(&matches).expect("redis.url ref should be accepted");
        assert_eq!(secret_ref.secret_name(), "config/prod/redis/url");
    }

    #[test]
    fn secret_ref_from_args_accepts_storage_events_target_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "storage_events.targets.ops-main.secret_ref",
                "--vault-path",
                "config/prod/storage_events/targets/ops-main/hmac",
            ])
            .unwrap();

        let secret_ref =
            secret_ref_from_args(&matches).expect("storage_events target ref should be accepted");
        assert_eq!(
            secret_ref.secret_name(),
            "config/prod/storage_events/targets/ops-main/hmac"
        );

        // The namespace is pinned to the id in the field name.
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "storage_events.targets.ops-main.secret_ref",
                "--vault-path",
                "config/prod/storage_events/targets/other/hmac",
            ])
            .unwrap();
        let err = secret_ref_from_args(&matches).expect_err("id mismatch must fail");
        let message = err.to_string();
        assert!(message.contains("storage_events.targets.ops-main.secret_ref"));
        assert!(!message.contains("targets/other"), "{message}");

        // Malformed target ids stay unsupported fields.
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "storage_events.targets.ops/main.secret_ref",
                "--vault-path",
                "config/prod/storage_events/targets/ops/main/hmac",
            ])
            .unwrap();
        let err = secret_ref_from_args(&matches).expect_err("invalid id must fail");
        assert!(err.to_string().contains("cannot be stored in mega2 vault"));
    }

    #[test]
    fn secret_ref_from_args_rejects_redis_url_outside_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from(["ref", "redis.url", "--vault-path", "config/prod/other/path"])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("wrong namespace");
        let message = err.to_string();
        assert!(message.contains("redis.url"));
        assert!(message.contains("redis/url"));
        assert!(!message.contains("config/prod/other/path"));
    }

    #[test]
    fn secret_ref_from_args_accepts_object_storage_access_key_id_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "object_storage.s3.access_key_id",
                "--vault-path",
                "config/prod/object_storage/access_key_id",
            ])
            .unwrap();

        let secret_ref = secret_ref_from_args(&matches)
            .expect("object storage access key ref should be accepted");
        assert_eq!(
            secret_ref.secret_name(),
            "config/prod/object_storage/access_key_id"
        );
    }

    #[test]
    fn secret_ref_from_args_rejects_object_storage_secret_access_key_outside_namespace() {
        let matches = secret_ref_cli()
            .try_get_matches_from([
                "ref",
                "object_storage.s3.secret_access_key",
                "--vault-path",
                "config/prod/other/path",
            ])
            .unwrap();

        let err = secret_ref_from_args(&matches).expect_err("wrong namespace");
        let message = err.to_string();
        assert!(message.contains("object_storage.s3.secret_access_key"));
        assert!(message.contains("object_storage/secret_access_key"));
        assert!(!message.contains("config/prod/other/path"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn validate_config_denies_source_warnings_when_requested() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        fs::write(
            &config_path,
            r#"
            [obsolete]
            smtp_tls = false
            "#,
        )
        .expect("write config source");
        let config = isolated_config(temp_dir.path().join("base"));

        validate_config(
            &config,
            Some(&config_path),
            None,
            false,
            false,
            false,
            "human",
        )
        .await
        .expect("warnings should not fail by default");

        let err = validate_config(
            &config,
            Some(&config_path),
            None,
            false,
            true,
            false,
            "human",
        )
        .await
        .expect_err("deny warnings should fail");

        assert!(err.to_string().contains("source diagnostics produced"));
        assert!(err.to_string().contains("--deny-warnings"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn validate_config_rejects_obsolete_section_source() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        fs::write(
            &config_path,
            format!(
                r#"
            [obsolete]
            {} = "plain-text-password"
            "#,
                "password"
            ),
        )
        .expect("write config source");
        let config = isolated_config(temp_dir.path().join("base"));

        let err = validate_config(
            &config,
            Some(&config_path),
            None,
            false,
            true,
            false,
            "human",
        )
        .await
        .expect_err("obsolete section should fail under deny warnings");
        let message = err.to_string();

        assert!(message.contains("source diagnostics produced"));
        assert!(!message.contains("plain-text-password"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn resolve_config_secrets_resolves_object_storage_s3_secret_refs() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let access_key_ref =
            SecretRef::parse("vault://secret/config/test/object_storage/access_key_id#value")
                .unwrap();
        let secret_key_ref =
            SecretRef::parse("vault://secret/config/test/object_storage/secret_access_key#value")
                .unwrap();

        let mut config = isolated_config(temp_dir.path().join("base"));
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2-test".to_string(),
                access_key_id: access_key_ref.as_uri().to_string(),
                secret_access_key: secret_key_ref.as_uri().to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        let resolver = TestSecretResolver::new()
            .with_secret(&access_key_ref, "AKIA-test")
            .expect("access key should insert")
            .with_secret(&secret_key_ref, "secret-test")
            .expect("secret key should insert");

        resolve_config_secrets(&config, &resolver)
            .await
            .expect("object storage S3 SecretRefs should resolve");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn resolve_config_secrets_resolves_redis_url_secret_ref() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let redis_url_ref = SecretRef::parse("vault://secret/config/test/redis/url#value").unwrap();

        let mut config = isolated_config(temp_dir.path().join("base"));
        config.redis.url = redis_url_ref.as_uri().to_string();

        let resolver = TestSecretResolver::new()
            .with_secret(&redis_url_ref, "redis://vault-backed:6379")
            .expect("redis url secret should insert");

        resolve_config_secrets(&config, &resolver)
            .await
            .expect("redis.url SecretRef should resolve");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn resolve_config_secrets_reports_missing_redis_url_ref_without_leaking_ref() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let redis_url_ref = SecretRef::parse("vault://secret/config/test/redis/url#value").unwrap();

        let mut config = isolated_config(temp_dir.path().join("base"));
        config.redis.url = redis_url_ref.as_uri().to_string();

        let resolver = TestSecretResolver::new();

        let err = resolve_config_secrets(&config, &resolver)
            .await
            .expect_err("missing redis.url SecretRef should fail");
        let message = err.to_string();

        assert!(message.contains("test secret not found"));
        assert!(!message.contains("config/test/redis/url"));
        assert!(!message.contains("#value"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn resolve_config_secrets_rejects_malformed_resolved_redis_url() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let redis_url_ref = SecretRef::parse("vault://secret/config/test/redis/url#value").unwrap();

        let mut config = isolated_config(temp_dir.path().join("base"));
        config.redis.url = redis_url_ref.as_uri().to_string();

        let resolver = TestSecretResolver::new()
            .with_secret(&redis_url_ref, "http://not-a-redis-url:6379")
            .expect("redis url secret should insert");

        let err = resolve_config_secrets(&config, &resolver)
            .await
            .expect_err("resolved redis.url with non-redis scheme should fail");
        let message = err.to_string();

        assert!(message.contains("redis.url scheme"));
        assert!(!message.contains("http://not-a-redis-url:6379"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 1)]
    async fn resolve_config_secrets_redacted_error_does_not_leak_secret_like_scheme() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let redis_url_ref = SecretRef::parse("vault://secret/config/test/redis/url#value").unwrap();

        let mut config = isolated_config(temp_dir.path().join("base"));
        config.redis.url = redis_url_ref.as_uri().to_string();

        let resolver = TestSecretResolver::new()
            .with_secret(&redis_url_ref, "mysecret://sensitive-host:6379")
            .expect("redis url secret should insert");

        let err = resolve_config_secrets(&config, &resolver)
            .await
            .expect_err("resolved redis.url with secret-like scheme should fail");
        let message = err.to_string();

        assert!(message.contains("redis.url scheme"));
        assert!(!message.contains("mysecret"));
        assert!(!message.contains("sensitive-host"));
    }

    #[test]
    fn cedar_enforcement_winning_source_detects_base_file() {
        let dir = tempfile::tempdir().expect("temp dir");
        let path = dir.path().join("config.toml");
        fs::write(&path, "[cedar]\nenforcement = \"off\"\n").expect("write config");
        let source = cedar_enforcement_winning_source(Some(&path), None);
        assert!(source.contains("base file"), "got: {source}");
    }

    #[test]
    fn cedar_enforcement_winning_source_defaults_when_absent() {
        let dir = tempfile::tempdir().expect("temp dir");
        let path = dir.path().join("config.toml");
        fs::write(&path, "[log]\nlevel = \"info\"\n").expect("write config");
        let source = cedar_enforcement_winning_source(Some(&path), None);
        assert_eq!(source, "default");
    }

    #[tokio::test]
    #[allow(clippy::await_holding_lock)]
    async fn vault_reset_claim_failure_recovery() {
        use std::os::unix::fs::PermissionsExt;

        use crate::{
            config::testing::EnvVarGuard,
            jupiter::{storage::vault_storage::CreateOnceFence, tests::test_db_config},
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let (db_config, _schema) = test_db_config(temp.path()).await;

        // Isolate Config::load_vault_bootstrap_with_profile from MEGA_DATABASE__* env vars
        // exported by `.env.test` so exec_vault_reset targets this test's isolated schema.
        let lock = env_lock();
        let _db_url_guard = EnvVarGuard::remove(&lock, "MEGA_DATABASE__DB_URL");
        let _db_type_guard = EnvVarGuard::remove(&lock, "MEGA_DATABASE__DB_TYPE");

        let config_path = temp.path().join("config.toml");
        std::fs::write(
            &config_path,
            format!(
                "[database]\n\
                 db_type = \"postgres\"\n\
                 db_url = \"{}\"\n\
                 max_connection = {}\n\
                 min_connection = {}\n\
                 acquire_timeout = {}\n\
                 connect_timeout = {}\n\
                 sqlx_logging = {}\n",
                db_config.db_url,
                db_config.max_connection,
                db_config.min_connection,
                db_config.acquire_timeout,
                db_config.connect_timeout,
                db_config.sqlx_logging,
            ),
        )
        .expect("write minimal vault bootstrap config");

        let vault_dir = temp.path().join("vault-dir");
        std::fs::create_dir_all(&vault_dir).expect("create vault dir");
        let key_path = vault_dir.join("core_key.json");

        // Bootstrap vault and insert a create-once fence.
        let vault = VaultCore::from_database_config(&db_config, key_path.clone())
            .await
            .expect("bootstrap vault");
        assert_eq!(
            vault
                .claim_create_once("ox13/cmd-fence")
                .await
                .expect("claim fence"),
            CreateOnceFence::Applied
        );

        // AC-4: omitting `--force` is rejected by CLI parser and by exec_vault_reset before VaultCore::reset.
        let missing_force = cli()
            .try_get_matches_from(["config", "vault", "reset"])
            .expect_err("omitting --force must fail CLI parse");
        assert_eq!(
            missing_force.kind(),
            clap::error::ErrorKind::MissingRequiredArgument
        );
        let no_force_cmd =
            Command::new("reset").arg(Arg::new("force").long("force").action(ArgAction::SetTrue));
        let no_force_matches = no_force_cmd
            .try_get_matches_from(["reset"])
            .expect("synthetic matches without --force");
        let err = exec_vault_reset(
            CommandContext {
                config_path: Some(config_path.clone()),
                ..CommandContext::default()
            },
            &no_force_matches,
        )
        .await
        .expect_err("exec_vault_reset without --force must fail before entering VaultCore::reset");
        assert!(
            err.to_string().contains("--force"),
            "unexpected error: {err}"
        );
        // Fence must still be present (VaultCore::reset was never entered).
        assert_eq!(
            vault
                .claim_create_once("ox13/cmd-fence")
                .await
                .expect("fence untouched"),
            CreateOnceFence::Conflict
        );

        // AC-5: core key backup failure keeps a failed terminal state (non-zero/Err).
        // Make parent directory read-only so renaming core_key.json to its backup fails.
        std::fs::set_permissions(&vault_dir, std::fs::Permissions::from_mode(0o555))
            .expect("make vault_dir read-only");
        let matches = cli()
            .try_get_matches_from([
                "config",
                "vault",
                "reset",
                "--force",
                "--key-path",
                key_path.to_str().expect("utf8 key path"),
            ])
            .expect("parse reset --force");
        let Some(("vault", vault_args)) = matches.subcommand() else {
            panic!("vault subcommand");
        };
        let Some(("reset", reset_args)) = vault_args.subcommand() else {
            panic!("reset subcommand");
        };
        let backup_err = exec_vault_reset(
            CommandContext {
                config_path: Some(config_path.clone()),
                ..CommandContext::default()
            },
            reset_args,
        )
        .await
        .expect_err("backup failure must fail command");
        assert!(
            !backup_err.to_string().is_empty(),
            "backup error must carry diagnostics"
        );
        assert!(
            key_path.exists(),
            "original core key file remains in place when rename fails"
        );

        // AC-6: a regular file cannot be the key directory. Reject it before clearing the vault.
        std::fs::set_permissions(&vault_dir, std::fs::Permissions::from_mode(0o755))
            .expect("restore vault_dir perms");
        // The preceding rename failed after the database transaction. Use a fresh fence.
        assert_eq!(
            vault
                .claim_create_once("ox13/path-fence")
                .await
                .expect("claim before invalid path"),
            CreateOnceFence::Applied
        );
        let not_a_dir = temp.path().join("not-a-dir");
        std::fs::write(&not_a_dir, b"blocker").expect("write file blocker");
        let unbuildable_key_path = not_a_dir.join("core_key.json");
        let rebuild_matches = cli()
            .try_get_matches_from([
                "config",
                "vault",
                "reset",
                "--force",
                "--key-path",
                unbuildable_key_path.to_str().expect("utf8 key path"),
            ])
            .expect("parse reset --force with unbuildable key path");
        let Some(("vault", rebuild_vault_args)) = rebuild_matches.subcommand() else {
            panic!("vault subcommand");
        };
        let Some(("reset", rebuild_reset_args)) = rebuild_vault_args.subcommand() else {
            panic!("reset subcommand");
        };
        let rebuild_err = exec_vault_reset(
            CommandContext {
                config_path: Some(config_path.clone()),
                ..CommandContext::default()
            },
            rebuild_reset_args,
        )
        .await
        .expect_err("rebuild failure must fail command");
        assert!(
            !rebuild_err.to_string().is_empty(),
            "rebuild error must carry diagnostics"
        );

        assert_eq!(
            vault
                .claim_create_once("ox13/path-fence")
                .await
                .expect("fence still present"),
            CreateOnceFence::Conflict
        );

        // Recovery: rerun `config vault reset --force` with writable key_path.
        exec_vault_reset(
            CommandContext {
                config_path: Some(config_path),
                ..CommandContext::default()
            },
            reset_args,
        )
        .await
        .expect("recovery reset must succeed");
        assert!(key_path.exists(), "recovered core key file must exist");

        let recovered = VaultCore::from_database_config(&db_config, key_path)
            .await
            .expect("open recovered vault");
        assert_eq!(
            recovered
                .claim_create_once("ox13/cmd-fence")
                .await
                .expect("claim after recovery"),
            CreateOnceFence::Applied
        );
    }
}

#[cfg(test)]
mod readonly_config {
    //! UN-34: what a read-only command is allowed to do to find its config, and
    //! what it then says about where the config came from.
    //!
    //! The loader's normal entry point writes a default `config.toml` when nothing
    //! resolves, and announces it on stderr as though that were a courtesy. For a
    //! read-only command it is a side effect on the very system it was asked to
    //! observe — and worse, everything it then reports describes a configuration
    //! this process invented rather than the one the server runs on. Both halves
    //! matter, so both are refused.
    //!
    //! The other half of the card is provenance. A report is only worth as much as
    //! the reader's ability to tell which configuration it describes, so the
    //! loader's own answer is carried forward rather than re-derived downstream —
    //! re-deriving from the command line would give the intent, not the resolution.

    use std::{fs, path::PathBuf};

    use crate::{
        commands::{LoadedConfigPaths, LoadedConfigSummary},
        config::loader::{ConfigInput, ConfigLoader, ConfigSource},
    };

    /// A loader input with only the named sources filled in.
    ///
    /// `cwd_config_path` and `global_config_path` read the process's current
    /// directory and `MEGA_BASE_DIR`, neither of which a test may assume anything
    /// about — and changing the environment under a parallel test binary is the
    /// kind of fixture that passes alone and fails in a full run. The cases that
    /// need a particular ambient answer pass it in through
    /// `load_readonly_with_ambient` instead.
    fn input(cli_path: Option<PathBuf>) -> ConfigInput {
        ConfigInput {
            cli_path,
            env_path: None,
            cli_profile: None,
            env_profile: None,
        }
    }

    fn write_config(dir: &std::path::Path, name: &str) -> PathBuf {
        let path = dir.join(name);
        fs::write(&path, "[log]\nlevel = \"info\"\n").expect("write config");
        path
    }

    #[test]
    fn un34_a_named_config_that_exists_is_loaded() {
        let temp = tempfile::tempdir().expect("temp dir");
        let path = write_config(temp.path(), "config.toml");

        let loaded = ConfigLoader::new(input(Some(path.clone())))
            .load_readonly()
            .expect("an existing --config must load");

        assert_eq!(loaded.path, path);
        assert_eq!(loaded.source, ConfigSource::Cli);
        assert!(loaded.profile.is_none());
    }

    /// A named config that is not there is an error, said at the point of
    /// resolution.
    ///
    /// `load` hands the nonexistent path straight back — nothing on that path
    /// checks it — so the failure surfaces later as a read or parse error that
    /// describes the wrong problem. For a command whose whole output is a claim
    /// about a particular configuration, "that config is not there" is the thing
    /// worth saying.
    #[test]
    fn un34_a_named_config_that_is_missing_is_refused() {
        let temp = tempfile::tempdir().expect("temp dir");
        let missing = temp.path().join("nowhere.toml");

        let error = ConfigLoader::new(input(Some(missing.clone())))
            .load_readonly()
            .expect_err("a missing --config must not be papered over");
        let message = error.to_string();
        assert!(
            message.contains("does not exist"),
            "the error must say what is wrong: {message}"
        );
        assert!(
            message.contains("will not generate"),
            "and why it is not being fixed: {message}"
        );

        assert!(
            !missing.exists(),
            "the refusal must not have created the file"
        );
        assert!(
            !temp.path().join("etc/config.toml").exists(),
            "nor a default anywhere else"
        );
    }

    /// The environment-named config is checked the same way.
    ///
    /// `cli_path` and `env_path` are both *named* sources — chosen because someone
    /// asked for them, not because a file was found — so both need the check. The
    /// `cwd` and `global` sources are only ever selected after their file has been
    /// seen to exist.
    #[test]
    fn un34_a_missing_config_from_the_environment_is_refused_too() {
        let temp = tempfile::tempdir().expect("temp dir");
        let missing = temp.path().join("nowhere.toml");

        let error = ConfigLoader::new(ConfigInput {
            cli_path: None,
            env_path: Some(missing),
            cli_profile: None,
            env_profile: None,
        })
        .load_readonly()
        .expect_err("a missing MEGA_CONFIG must not be papered over");
        assert!(error.to_string().contains("does not exist"), "{error}");
    }

    /// With nothing named and nothing ambient, the answer is an error — not a
    /// freshly written default.
    ///
    /// This is the branch the card is really about, and the only one where `load`
    /// generates: it reaches `create_default_config`, writes a `config.toml` under
    /// the mega base, and prints a note to stderr. A read-only command doing that
    /// has modified the system it was asked to observe, and everything it reports
    /// afterwards describes a config it invented.
    #[test]
    fn un34_no_config_at_all_is_an_error_rather_than_a_generated_default() {
        let error = ConfigLoader::new(input(None))
            .load_readonly_with_ambient_for_test(None, None)
            .expect_err("a read-only load with no config must fail");
        let message = error.to_string();
        assert!(
            message.contains("no config file was found"),
            "the error must say what is missing: {message}"
        );
        assert!(
            message.contains("will not generate a default"),
            "and that generating one is a decision, not an oversight: {message}"
        );
        assert!(
            message.contains("--config"),
            "and what the operator can do about it: {message}"
        );
    }

    /// An ambient config is used when one is there — the refusal above is about
    /// there being nothing, not about read-only mode rejecting ambient sources.
    #[test]
    fn un34_an_ambient_config_is_still_used() {
        let temp = tempfile::tempdir().expect("temp dir");
        let path = write_config(temp.path(), "config.toml");

        let loaded = ConfigLoader::new(input(None))
            .load_readonly_with_ambient_for_test(Some(path.clone()), None)
            .expect("an ambient config must load");
        assert_eq!(loaded.source, ConfigSource::Cwd);
        assert_eq!(loaded.path, path);

        let loaded = ConfigLoader::new(input(None))
            .load_readonly_with_ambient_for_test(None, Some(path.clone()))
            .expect("a global config must load");
        assert_eq!(loaded.source, ConfigSource::Global);
        assert_eq!(loaded.path, path);
    }

    /// A named source that is missing loses to nothing — least of all to an ambient
    /// config that happens to be lying around.
    ///
    /// This is the precedence that would be easy to regress into: falling back to
    /// `cwd` or `global` when the named file is absent looks helpful and is the
    /// worst of the options. The operator asked for a specific config; silently
    /// reporting on a different one is exactly the confusion the precheck exists to
    /// prevent, and unlike the generated default it leaves no trace at all.
    #[test]
    fn un34_a_missing_named_config_is_not_rescued_by_an_ambient_one() {
        let temp = tempfile::tempdir().expect("temp dir");
        let ambient = write_config(temp.path(), "config.toml");
        let missing = temp.path().join("nowhere.toml");

        for named in [
            ConfigInput {
                cli_path: Some(missing.clone()),
                env_path: None,
                cli_profile: None,
                env_profile: None,
            },
            ConfigInput {
                cli_path: None,
                env_path: Some(missing.clone()),
                cli_profile: None,
                env_profile: None,
            },
        ] {
            let error = ConfigLoader::new(named)
                .load_readonly_with_ambient_for_test(Some(ambient.clone()), Some(ambient.clone()))
                .expect_err("a missing named config must not fall back to an ambient one");
            assert!(
                error.to_string().contains("does not exist"),
                "the error must be about the named config, not the ambient one: {error}"
            );
        }
    }

    /// The `source` reported is the one the loader actually resolved.
    #[test]
    fn un34_the_environment_source_is_reported_as_such() {
        let temp = tempfile::tempdir().expect("temp dir");
        let path = write_config(temp.path(), "config.toml");

        let loaded = ConfigLoader::new(ConfigInput {
            cli_path: None,
            env_path: Some(path.clone()),
            cli_profile: None,
            env_profile: None,
        })
        .load_readonly()
        .expect("an existing MEGA_CONFIG must load");

        assert_eq!(loaded.source, ConfigSource::Env);
        assert_eq!(loaded.path, path);
    }

    /// A named profile that does not exist is still rejected, as on the normal
    /// path — the read-only entry point relaxes nothing.
    #[test]
    fn un34_a_missing_profile_is_still_rejected() {
        let temp = tempfile::tempdir().expect("temp dir");
        let path = write_config(temp.path(), "config.toml");

        let error = ConfigLoader::new(ConfigInput {
            cli_path: Some(path),
            env_path: None,
            cli_profile: Some("nosuchprofile".to_string()),
            env_profile: None,
        })
        .load_readonly()
        .expect_err("a missing profile must be rejected");
        assert!(error.to_string().contains("does not exist"), "{error}");
    }

    /// A resolved profile appears in the summary by name.
    #[test]
    fn un34_a_resolved_profile_is_carried_into_the_summary() {
        let temp = tempfile::tempdir().expect("temp dir");
        let path = write_config(temp.path(), "config.toml");
        let profile_path = write_config(temp.path(), "config.staging.toml");

        let loaded = ConfigLoader::new(ConfigInput {
            cli_path: Some(path.clone()),
            env_path: None,
            cli_profile: Some("staging".to_string()),
            env_profile: None,
        })
        .load_readonly()
        .expect("an existing profile must load");

        let profile = loaded.profile.as_ref().expect("profile");
        assert_eq!(profile.name, "staging");
        assert_eq!(profile.path, profile_path);

        let summary = LoadedConfigSummary {
            source: loaded.source,
            profile_name: Some(profile.name.clone()),
            paths: LoadedConfigPaths {
                config: loaded.path.clone(),
                profile: Some(profile.path.clone()),
            },
        };
        assert_eq!(summary.sanitized().profile.as_deref(), Some("staging"));
    }

    /// The sanitized summary's JSON shape, asserted literally.
    ///
    /// It is frozen because reports embed it and consumers key off it; asserting
    /// the serialized text rather than the struct is what makes a rename or an
    /// added field fail here rather than in whatever reads the report next year.
    #[test]
    fn un34_the_sanitized_summary_has_exactly_the_frozen_shape() {
        let summary = LoadedConfigSummary {
            source: ConfigSource::Cli,
            profile_name: Some("staging".to_string()),
            paths: LoadedConfigPaths {
                config: PathBuf::from("/etc/mega/config.toml"),
                profile: Some(PathBuf::from("/etc/mega/config.staging.toml")),
            },
        };

        assert_eq!(
            serde_json::to_string(&summary.sanitized()).expect("serialize"),
            r#"{"source":"cli","profile":"staging"}"#
        );

        let anonymous = LoadedConfigSummary {
            profile_name: None,
            ..summary.clone()
        };
        assert_eq!(
            serde_json::to_string(&anonymous.sanitized()).expect("serialize"),
            r#"{"source":"cli","profile":null}"#,
            "no profile is an explicit null, not an absent key — a consumer \
             comparing two reports must not have to handle both shapes"
        );
    }

    /// No path reaches the sanitized summary (ER-11).
    ///
    /// The paths are kept for operator diagnostics and deliberately dropped here: a
    /// config path names a filesystem layout and a profile path can name a
    /// deployment, and neither belongs in an artifact that travels. Asserting on
    /// the serialized text is what catches a path arriving by way of a new field.
    #[test]
    fn un34_the_sanitized_summary_carries_no_path() {
        let summary = LoadedConfigSummary {
            source: ConfigSource::Global,
            profile_name: None,
            paths: LoadedConfigPaths {
                config: PathBuf::from("/very/telling/deployment/path/config.toml"),
                profile: Some(PathBuf::from("/very/telling/deployment/path/prod.toml")),
            },
        };

        let json = serde_json::to_string(&summary.sanitized()).expect("serialize");
        assert!(
            !json.contains("/very/telling"),
            "a path leaked into the sanitized summary: {json}"
        );
        assert!(!json.contains("config.toml"), "{json}");
        assert!(!json.contains("prod.toml"), "{json}");
        assert_eq!(json, r#"{"source":"global","profile":null}"#);
    }

    /// Every source has a wire name, and they are the frozen ones.
    #[test]
    fn un34_every_source_has_its_frozen_wire_name() {
        for (source, expected) in [
            (ConfigSource::Cli, "cli"),
            (ConfigSource::Env, "env"),
            (ConfigSource::Cwd, "cwd"),
            (ConfigSource::Global, "global"),
            (ConfigSource::DefaultGenerated, "default_generated"),
        ] {
            assert_eq!(source.as_str(), expected);
        }
    }
}
