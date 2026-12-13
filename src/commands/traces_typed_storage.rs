//! `mega2 traces storage` maintenance commands.
//!
//! `prepare-indexes` builds the typed-migration keyset indexes on a connection
//! acquired for this command. `begin` captures W0. Production begin stays
//! closed until a later release and is rejected before a config or database is
//! opened.

use std::{
    io::Read,
    time::{Duration, Instant},
};

use clap::{ArgMatches, Command};

use crate::{
    commands::{CommandContext, require_config, unknown_subcommand},
    common::errors::{MegaError, MegaResult},
    config::loader::ConfigSource,
    jupiter::{
        service::trace_typed_migration_service::{
            JOURNAL_KEYSET_INDEX, KEYSET_STATEMENT_TIMEOUT_SECONDS, RecoveryInput,
            VISIBLE_KEYSET_INDEX, abort_typed_maintenance, activate_typed_history,
            begin_typed_maintenance, current_storage_state, import_visible_history,
            prepare_keyset_indexes, record_typed_recovery, verify_active_visible,
            verify_visible_history,
        },
        storage::{
            init::postgres_connection,
            object_storage::build_object_storage,
            trace_storage_state_storage::{PRODUCTION_BEGIN_ENABLED, RECOVERY_EVIDENCE_MAX_BYTES},
            trace_typed_admission_storage::{ARCHIVE_GATE_CLOSED, ARCHIVE_GATE_OPEN},
            trace_typed_storage::{
                ImportCapacityLimits, acknowledge_wal_reflected, reconcile_expired_reservations,
            },
        },
    },
};

pub fn cli() -> Command {
    Command::new("storage")
        .about("Typed traces storage maintenance")
        .subcommand_required(true)
        .arg_required_else_help(true)
        .subcommand(
            Command::new("prepare-indexes")
                .about("Build the C collation keyset indexes on an independent connection"),
        )
        .subcommand(
            Command::new("begin")
                .about("Capture watermarks and move legacy storage to importing")
                .arg(
                    clap::Arg::new("maintenance-id")
                        .long("maintenance-id")
                        .value_name("ID")
                        .required(true)
                        .help("Maintenance generation id"),
                ),
        )
        .subcommand(
            Command::new("activate")
                .about("Move ready typed storage to active after the recovery gate"),
        )
        .subcommand(Command::new("abort").about(
            "Return importing or ready storage to legacy and drop this round's maintenance evidence",
        ))
        .subcommand(
            Command::new("import")
                .about("Import visible historical objects from the committed cursor")
                .arg(required_i64(
                    "wal-increment-limit",
                    "BYTES",
                    "Maximum WAL growth in bytes before the next page stops",
                ))
                .arg(required_i64(
                    "archive-delay-limit",
                    "SECONDS",
                    "Maximum archive delay in seconds before the next page stops",
                ))
                .arg(required_string(
                    "data-probe-id",
                    "PROBE",
                    "Data-volume probe id passed to mega2_volume_sample",
                ))
                .arg(required_i64(
                    "data-free-floor",
                    "BYTES",
                    "Minimum free bytes on the data volume",
                ))
                .arg(required_i64(
                    "sample-max-age",
                    "SECONDS",
                    "Maximum age of the data-volume sample in seconds",
                ))
                .arg(required_i64(
                    "orphan-threshold",
                    "COUNT",
                    "Maximum typed blob rows that have no visible membership",
                )),
        )
        .subcommand(
            Command::new("verify")
                .about("Compare every visible member with its typed row")
                .arg(
                    clap::Arg::new("read-only")
                        .long("read-only")
                        .action(clap::ArgAction::SetTrue)
                        .help("Compare only and leave storage state unchanged"),
                ),
        )
        .subcommand(
            Command::new("admission")
                .about("Typed publish admission singleton")
                .subcommand_required(true)
                .arg_required_else_help(true)
                .subcommand(admission_set_cli())
                .subcommand(
                    Command::new("reconcile")
                        .about("Delete expired reservation rows and subtract their bytes once"),
                ),
        )
        .subcommand(
            Command::new("record-recovery")
                .about("Record the ready generation's recovery receipt without activating")
                .arg(
                    clap::Arg::new("maintenance-id")
                        .long("maintenance-id")
                        .value_name("ID")
                        .required(true)
                        .help("Maintenance generation id recorded by begin"),
                )
                .arg(
                    clap::Arg::new("evidence-fd")
                        .long("evidence-fd")
                        .value_name("FD")
                        .required(true)
                        .allow_hyphen_values(true)
                        .value_parser(clap::value_parser!(i32))
                        .help("Open file descriptor of the operator recovery receipt"),
                )
                .arg(required_string(
                    "source-digest",
                    "HEX",
                    "Lowercase SHA-256 hex of the evidence bytes",
                ))
                .arg(required_string(
                    "db-backup-digest",
                    "HEX",
                    "Lowercase SHA-256 hex of the database backup",
                ))
                .arg(required_string(
                    "object-backup-digest",
                    "HEX",
                    "Lowercase SHA-256 hex of the object backup",
                )),
        )
}

fn required_i64(name: &'static str, value_name: &'static str, help: &'static str) -> clap::Arg {
    clap::Arg::new(name)
        .long(name)
        .value_name(value_name)
        .help(help)
        .required(true)
        .allow_hyphen_values(true)
        .value_parser(clap::value_parser!(i64))
}

fn required_string(name: &'static str, value_name: &'static str, help: &'static str) -> clap::Arg {
    clap::Arg::new(name)
        .long(name)
        .value_name(value_name)
        .help(help)
        .required(true)
}

fn admission_set_cli() -> Command {
    Command::new("set")
        .about("Write the admission singleton row")
        .arg(required_i64(
            "reserved-byte-limit",
            "BYTES",
            "In-flight reserved byte limit",
        ))
        .arg(
            clap::Arg::new("archive-gate")
                .long("archive-gate")
                .value_name("open|closed")
                .required(true)
                .value_parser(["open", "closed"])
                .help("Explicit archive gate"),
        )
        .arg(
            clap::Arg::new("archive-delay-limit")
                .long("archive-delay-limit")
                .value_name("SECONDS")
                .allow_hyphen_values(true)
                .value_parser(clap::value_parser!(i64))
                .help("Archive delay limit in seconds; required when the gate is open"),
        )
        .arg(required_i64(
            "instance-limit",
            "COUNT",
            "Deployment instance limit",
        ))
        .arg(required_i64("wal-coefficient", "FACTOR", "WAL multiplier"))
        .arg(required_i64(
            "external-wal-bytes",
            "BYTES",
            "External WAL bytes",
        ))
        .arg(required_i64(
            "data-coefficient",
            "FACTOR",
            "Data multiplier",
        ))
        .arg(required_i64(
            "external-data-bytes",
            "BYTES",
            "External data bytes",
        ))
        .arg(required_i64(
            "data-fixed-bytes",
            "BYTES",
            "Fixed data bytes per publish",
        ))
        .arg(required_i64(
            "data-per-object-bytes",
            "BYTES",
            "Fixed data bytes per object",
        ))
        .arg(required_i64(
            "wal-fixed-bytes",
            "BYTES",
            "Fixed WAL bytes per publish",
        ))
        .arg(required_i64(
            "wal-per-object-bytes",
            "BYTES",
            "Fixed WAL bytes per object",
        ))
        .arg(optional_i64(
            "data-volume-margin",
            "BYTES",
            "Extra free bytes reserved on the data volume",
        ))
        .arg(optional_i64(
            "wal-volume-margin",
            "BYTES",
            "Extra free bytes reserved on the WAL volume",
        ))
        .arg(optional_string(
            "data-probe-id",
            "PROBE",
            "Data-volume probe id passed to mega2_volume_sample",
        ))
        .arg(optional_string(
            "wal-probe-id",
            "PROBE",
            "WAL-volume probe id passed to mega2_volume_sample",
        ))
        .arg(optional_i64(
            "probe-fresh-seconds",
            "SECONDS",
            "Maximum age of a volume sample",
        ))
        .arg(optional_i64(
            "wal-reflected-bytes",
            "BYTES",
            "Operator statement that the WAL directory reflected this many bytes",
        ))
}

fn optional_i64(name: &'static str, value_name: &'static str, help: &'static str) -> clap::Arg {
    clap::Arg::new(name)
        .long(name)
        .value_name(value_name)
        .allow_hyphen_values(true)
        .value_parser(clap::value_parser!(i64))
        .help(help)
}

fn optional_string(name: &'static str, value_name: &'static str, help: &'static str) -> clap::Arg {
    clap::Arg::new(name)
        .long(name)
        .value_name(value_name)
        .help(help)
}

/// Validated admission singleton values. Volume margins stay NULL until TRB-63.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct AdmissionSet {
    pub reserved_byte_limit: i64,
    pub archive_gate: String,
    pub archive_delay_limit: Option<i64>,
    pub instance_limit: i64,
    pub wal_coefficient: i64,
    pub external_wal_bytes: i64,
    pub data_coefficient: i64,
    pub external_data_bytes: i64,
    pub data_fixed_bytes: i64,
    pub data_per_object_bytes: i64,
    pub wal_fixed_bytes: i64,
    pub wal_per_object_bytes: i64,
    pub data_free_bytes: Option<i64>,
    pub wal_free_bytes: Option<i64>,
    pub data_probe_id: Option<String>,
    pub wal_probe_id: Option<String>,
    pub probe_fresh_seconds: Option<i64>,
    pub wal_reflected_bytes: Option<i64>,
}

pub(crate) fn admission_set_from_args(args: &ArgMatches) -> Result<AdmissionSet, MegaError> {
    let gate = args
        .get_one::<String>("archive-gate")
        .cloned()
        .ok_or_else(|| admission_error("--archive-gate is required"))?;
    Ok(AdmissionSet {
        reserved_byte_limit: required_limit(args, "reserved-byte-limit")?,
        archive_gate: gate,
        archive_delay_limit: args.get_one::<i64>("archive-delay-limit").copied(),
        instance_limit: required_limit(args, "instance-limit")?,
        wal_coefficient: required_limit(args, "wal-coefficient")?,
        external_wal_bytes: required_limit(args, "external-wal-bytes")?,
        data_coefficient: required_limit(args, "data-coefficient")?,
        external_data_bytes: required_limit(args, "external-data-bytes")?,
        data_fixed_bytes: required_limit(args, "data-fixed-bytes")?,
        data_per_object_bytes: required_limit(args, "data-per-object-bytes")?,
        wal_fixed_bytes: required_limit(args, "wal-fixed-bytes")?,
        wal_per_object_bytes: required_limit(args, "wal-per-object-bytes")?,
        data_free_bytes: args.get_one::<i64>("data-volume-margin").copied(),
        wal_free_bytes: args.get_one::<i64>("wal-volume-margin").copied(),
        data_probe_id: args.get_one::<String>("data-probe-id").cloned(),
        wal_probe_id: args.get_one::<String>("wal-probe-id").cloned(),
        probe_fresh_seconds: args.get_one::<i64>("probe-fresh-seconds").copied(),
        wal_reflected_bytes: args.get_one::<i64>("wal-reflected-bytes").copied(),
    })
}

fn validate_admission(set: &AdmissionSet) -> Result<(), MegaError> {
    if set.reserved_byte_limit < 0 {
        return Err(admission_error("--reserved-byte-limit must be >= 0"));
    }
    if set.archive_gate != ARCHIVE_GATE_OPEN && set.archive_gate != ARCHIVE_GATE_CLOSED {
        return Err(admission_error("--archive-gate must be open or closed"));
    }
    if set.archive_gate == ARCHIVE_GATE_OPEN {
        match set.archive_delay_limit {
            Some(value) if value > 0 => {}
            _ => {
                return Err(admission_error(
                    "open archive gate requires a positive --archive-delay-limit",
                ));
            }
        }
    } else if set.archive_delay_limit.is_some_and(|value| value <= 0) {
        return Err(admission_error("--archive-delay-limit must be > 0"));
    }
    if set.instance_limit < 1 {
        return Err(admission_error("--instance-limit must be >= 1"));
    }
    if set.wal_coefficient < 1 {
        return Err(admission_error("--wal-coefficient must be >= 1"));
    }
    if set.external_wal_bytes < 0 {
        return Err(admission_error("--external-wal-bytes must be >= 0"));
    }
    if set.data_coefficient < 1 {
        return Err(admission_error("--data-coefficient must be >= 1"));
    }
    if set.external_data_bytes < 0 {
        return Err(admission_error("--external-data-bytes must be >= 0"));
    }
    for (name, value) in [
        ("--data-fixed-bytes", set.data_fixed_bytes),
        ("--data-per-object-bytes", set.data_per_object_bytes),
        ("--wal-fixed-bytes", set.wal_fixed_bytes),
        ("--wal-per-object-bytes", set.wal_per_object_bytes),
        ("--data-volume-margin", set.data_free_bytes.unwrap_or(0)),
        ("--wal-volume-margin", set.wal_free_bytes.unwrap_or(0)),
    ] {
        if value < 0 {
            return Err(admission_error(format!("{name} must be >= 0")));
        }
    }
    if set.wal_reflected_bytes.is_some_and(|value| value < 0) {
        return Err(admission_error("--wal-reflected-bytes must be >= 0"));
    }
    if set.probe_fresh_seconds.is_some_and(|value| value <= 0) {
        return Err(admission_error("--probe-fresh-seconds must be > 0"));
    }
    if set.data_probe_id.as_deref() == Some("") || set.wal_probe_id.as_deref() == Some("") {
        return Err(admission_error("probe id must not be empty"));
    }
    Ok(())
}

/// Write the singleton row, creating it when absent and leaving volume columns alone.
pub(crate) async fn admission_set(
    db: &sea_orm::DatabaseConnection,
    set: &AdmissionSet,
) -> Result<(), MegaError> {
    validate_admission(set)?;
    use sea_orm::{ConnectionTrait, DbBackend, Statement};
    db.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        "INSERT INTO trace_typed_admission (
            singleton, reserved_byte_limit, archive_gate, archive_delay_seconds,
            instance_limit, wal_coefficient, external_wal_bytes,
            data_coefficient, external_data_bytes,
            data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes,
            data_free_bytes, wal_free_bytes, data_probe_id, wal_probe_id, probe_fresh_seconds
         ) VALUES (true, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
         ON CONFLICT (singleton) DO UPDATE SET
            reserved_byte_limit = EXCLUDED.reserved_byte_limit,
            archive_gate = EXCLUDED.archive_gate,
            archive_delay_seconds = EXCLUDED.archive_delay_seconds,
            instance_limit = EXCLUDED.instance_limit,
            wal_coefficient = EXCLUDED.wal_coefficient,
            external_wal_bytes = EXCLUDED.external_wal_bytes,
            data_coefficient = EXCLUDED.data_coefficient,
            external_data_bytes = EXCLUDED.external_data_bytes,
            data_fixed_bytes = EXCLUDED.data_fixed_bytes,
            data_per_object_bytes = EXCLUDED.data_per_object_bytes,
            wal_fixed_bytes = EXCLUDED.wal_fixed_bytes,
            wal_per_object_bytes = EXCLUDED.wal_per_object_bytes,
            data_free_bytes = COALESCE(EXCLUDED.data_free_bytes, trace_typed_admission.data_free_bytes),
            wal_free_bytes = COALESCE(EXCLUDED.wal_free_bytes, trace_typed_admission.wal_free_bytes),
            data_probe_id = COALESCE(EXCLUDED.data_probe_id, trace_typed_admission.data_probe_id),
            wal_probe_id = COALESCE(EXCLUDED.wal_probe_id, trace_typed_admission.wal_probe_id),
            probe_fresh_seconds = COALESCE(EXCLUDED.probe_fresh_seconds, trace_typed_admission.probe_fresh_seconds)",
        [
            sea_orm::Value::from(set.reserved_byte_limit),
            sea_orm::Value::from(set.archive_gate.clone()),
            sea_orm::Value::from(set.archive_delay_limit),
            sea_orm::Value::from(set.instance_limit),
            sea_orm::Value::from(set.wal_coefficient),
            sea_orm::Value::from(set.external_wal_bytes),
            sea_orm::Value::from(set.data_coefficient),
            sea_orm::Value::from(set.external_data_bytes),
            sea_orm::Value::from(set.data_fixed_bytes),
            sea_orm::Value::from(set.data_per_object_bytes),
            sea_orm::Value::from(set.wal_fixed_bytes),
            sea_orm::Value::from(set.wal_per_object_bytes),
            sea_orm::Value::from(set.data_free_bytes),
            sea_orm::Value::from(set.wal_free_bytes),
            sea_orm::Value::from(set.data_probe_id.clone()),
            sea_orm::Value::from(set.wal_probe_id.clone()),
            sea_orm::Value::from(set.probe_fresh_seconds.map(|value| value as i32)),
        ],
    ))
    .await
    .map_err(|error| admission_error(format!("write admission row: {error}")))?;
    Ok(())
}

/// Write only the volume columns. A missing singleton row stays missing.
pub(crate) async fn admission_set_volume(
    db: &sea_orm::DatabaseConnection,
    data_free_bytes: i64,
    wal_free_bytes: i64,
    data_probe_id: &str,
    wal_probe_id: &str,
    probe_fresh_seconds: i64,
) -> Result<bool, MegaError> {
    let set = AdmissionSet {
        reserved_byte_limit: 0,
        archive_gate: ARCHIVE_GATE_CLOSED.to_owned(),
        archive_delay_limit: None,
        instance_limit: 1,
        wal_coefficient: 1,
        external_wal_bytes: 0,
        data_coefficient: 1,
        external_data_bytes: 0,
        data_fixed_bytes: 0,
        data_per_object_bytes: 0,
        wal_fixed_bytes: 0,
        wal_per_object_bytes: 0,
        data_free_bytes: Some(data_free_bytes),
        wal_free_bytes: Some(wal_free_bytes),
        data_probe_id: Some(data_probe_id.to_owned()),
        wal_probe_id: Some(wal_probe_id.to_owned()),
        probe_fresh_seconds: Some(probe_fresh_seconds),
        wal_reflected_bytes: None,
    };
    validate_admission(&set)?;
    use sea_orm::{ConnectionTrait, DbBackend, Statement};
    let updated = db
        .execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE trace_typed_admission SET
                data_free_bytes = $1,
                wal_free_bytes = $2,
                data_probe_id = $3,
                wal_probe_id = $4,
                probe_fresh_seconds = $5
             WHERE singleton",
            [
                sea_orm::Value::from(data_free_bytes),
                sea_orm::Value::from(wal_free_bytes),
                sea_orm::Value::from(data_probe_id.to_owned()),
                sea_orm::Value::from(wal_probe_id.to_owned()),
                sea_orm::Value::from(i32::try_from(probe_fresh_seconds).unwrap_or(i32::MAX)),
            ],
        ))
        .await
        .map_err(|error| admission_error(format!("write volume margins: {error}")))?;
    Ok(updated.rows_affected() == 1)
}

pub(crate) async fn admission_reconcile(
    db: &sea_orm::DatabaseConnection,
) -> Result<crate::jupiter::storage::trace_typed_storage::ReservationReconcile, MegaError> {
    reconcile_expired_reservations(db).await
}

async fn admission(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage admission")?;
    named_config_for_begin(source).map_err(|_| admission_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let result = match args.subcommand() {
        Some(("set", sub)) => match admission_set_from_args(sub) {
            Ok(set) => match admission_set(&db, &set).await {
                Ok(()) => match set.wal_reflected_bytes {
                    Some(bytes) => acknowledge_wal_reflected(&db, bytes).await,
                    None => Ok(()),
                },
                Err(error) => Err(error),
            },
            Err(error) => Err(error),
        },
        Some(("reconcile", _)) => admission_reconcile(&db)
            .await
            .map(|report| {
                println!(
                    "admission reconcile ok: deleted_rows={} released_bytes={} reserved_bytes={}",
                    report.deleted_rows, report.released_bytes, report.reserved_total
                );
            })
            .map_err(|error| admission_error(error.to_string())),
        Some((cmd, _)) => Err(unknown_subcommand(cmd)),
        None => Err(unknown_subcommand("traces storage admission")),
    };
    db.close()
        .await
        .map_err(|error| admission_error(format!("close database: {error}")))?;
    match result {
        Ok(()) => {
            if let Some(("set", _)) = args.subcommand() {
                println!("admission set ok");
            }
            Ok(())
        }
        Err(error) => Err(error),
    }
}

fn admission_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage admission: {message}"))
}

/// The six import limits, with no defaults. A missing flag never reaches import.
pub(crate) fn import_limits(args: &ArgMatches) -> Result<ImportCapacityLimits, MegaError> {
    Ok(ImportCapacityLimits {
        wal_increment_limit: required_limit(args, "wal-increment-limit")?,
        archive_delay_limit: required_limit(args, "archive-delay-limit")?,
        data_probe_id: args
            .get_one::<String>("data-probe-id")
            .cloned()
            .ok_or_else(|| import_error("--data-probe-id is required"))?,
        data_free_floor: required_limit(args, "data-free-floor")?,
        sample_max_age_seconds: required_limit(args, "sample-max-age")?,
        orphan_threshold: required_limit(args, "orphan-threshold")?,
    })
}

fn required_limit(args: &ArgMatches, name: &str) -> Result<i64, MegaError> {
    args.get_one::<i64>(name)
        .copied()
        .ok_or_else(|| import_error(format!("--{name} is required")))
}

/// Refuse production begin while `PRODUCTION_BEGIN_ENABLED` is false.
/// This runs before config and database access.
pub(crate) fn production_begin_gate() -> Result<(), MegaError> {
    if PRODUCTION_BEGIN_ENABLED {
        Ok(())
    } else {
        Err(MegaError::Other(
            "traces storage begin: production begin is closed".to_owned(),
        ))
    }
}

pub async fn exec(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    match args.subcommand() {
        Some(("prepare-indexes", _)) => prepare(ctx).await,
        Some(("begin", sub)) => begin(ctx, sub).await,
        Some(("activate", _)) => activate(ctx).await,
        Some(("abort", _)) => abort(ctx).await,
        Some(("import", sub)) => import(ctx, sub).await,
        Some(("verify", sub)) => verify(ctx, sub).await,
        Some(("admission", sub)) => admission(ctx, sub).await,
        Some(("record-recovery", sub)) => record_recovery(ctx, sub).await,
        Some((cmd, _)) => Err(unknown_subcommand(cmd)),
        None => Err(unknown_subcommand("traces storage")),
    }
}

async fn prepare(ctx: CommandContext) -> MegaResult {
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage prepare-indexes")?;
    named_config(source)?;
    let db = postgres_connection(&config.database).await?;
    let prepared = prepare_keyset_indexes(&db).await;
    db.close()
        .await
        .map_err(|error| command_error(format!("close database: {error}")))?;
    let report = prepared.map_err(command_error)?;
    println!(
        "prepare-indexes ok: {VISIBLE_KEYSET_INDEX}={} {JOURNAL_KEYSET_INDEX}={} lock_timeout_seconds={} statement_timeout_seconds={}",
        report.visible_valid,
        report.journal_valid,
        report.lock_timeout_seconds,
        report.statement_timeout_seconds
    );
    Ok(())
}

fn named_config(source: Option<ConfigSource>) -> MegaResult {
    match source {
        Some(ConfigSource::Cli | ConfigSource::Env) => Ok(()),
        other => Err(command_error(format!(
            "configuration was not named; pass --config <path> or set MEGA_CONFIG (source: {})",
            other.map_or("none", ConfigSource::as_str)
        ))),
    }
}

fn command_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage prepare-indexes: {message}"))
}

async fn begin(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    production_begin_gate()?;
    let maintenance_id = args
        .get_one::<String>("maintenance-id")
        .map(String::as_str)
        .ok_or_else(|| begin_error("maintenance id is required"))?;
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage begin")?;
    named_config_for_begin(source)?;
    let db = postgres_connection(&config.database).await?;
    let begun = begin_typed_maintenance(&db, maintenance_id).await;
    db.close()
        .await
        .map_err(|error| begin_error(format!("close database: {error}")))?;
    let report = begun.map_err(begin_error)?;
    println!(
        "begin ok: state={} journal_count={} visible_count={}",
        report.state, report.journal_count, report.visible_count
    );
    Ok(())
}

fn named_config_for_begin(source: Option<ConfigSource>) -> MegaResult {
    match source {
        Some(ConfigSource::Cli | ConfigSource::Env) => Ok(()),
        other => Err(begin_error(format!(
            "configuration was not named; pass --config <path> or set MEGA_CONFIG (source: {})",
            other.map_or("none", ConfigSource::as_str)
        ))),
    }
}

fn begin_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage begin: {message}"))
}

async fn activate(ctx: CommandContext) -> MegaResult {
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage activate")?;
    named_config_for_begin(source).map_err(|_| activate_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let activated = activate_typed_history(&db).await;
    db.close()
        .await
        .map_err(|error| activate_error(format!("close database: {error}")))?;
    let report = activated.map_err(activate_error)?;
    println!("activate ok: state={}", report.state);
    Ok(())
}

fn activate_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage activate: {message}"))
}

async fn abort(ctx: CommandContext) -> MegaResult {
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage abort")?;
    named_config_for_begin(source).map_err(|_| abort_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let aborted = abort_typed_maintenance(&db).await;
    db.close()
        .await
        .map_err(|error| abort_error(format!("close database: {error}")))?;
    let report = aborted.map_err(abort_error)?;
    println!("abort ok: state={}", report.state);
    Ok(())
}

fn abort_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage abort: {message}"))
}

async fn import(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let limits = import_limits(args)?;
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage import")?;
    named_config_for_begin(source).map_err(|_| import_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let store = build_object_storage(&config.object_storage)
        .await
        .map_err(import_error)?;
    let deadline = Instant::now()
        + Duration::from_secs(u64::try_from(KEYSET_STATEMENT_TIMEOUT_SECONDS).unwrap_or(1800));
    let imported = import_visible_history(&db, &store, &limits, deadline).await;
    db.close()
        .await
        .map_err(|error| import_error(format!("close database: {error}")))?;
    let report = imported.map_err(import_error)?;
    if let Some(stop) = report.stop {
        return Err(import_error(format!(
            "{stop:?}; committed_objects={}",
            report.committed_objects
        )));
    }
    println!("import ok: objects={}", report.committed_objects);
    Ok(())
}

fn import_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage import: {message}"))
}

async fn verify(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let read_only = args.get_flag("read-only");
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage verify")?;
    named_config_for_begin(source).map_err(|_| verify_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let store = build_object_storage(&config.object_storage)
        .await
        .map_err(verify_error)?;
    let deadline = Instant::now()
        + Duration::from_secs(u64::try_from(KEYSET_STATEMENT_TIMEOUT_SECONDS).unwrap_or(1800));
    let state = current_storage_state(&db).await.map_err(verify_error)?;
    let outcome = if state == "active" {
        verify_active_visible(&db, &store, None, read_only, deadline)
            .await
            .map(|report| {
                let groups = report
                    .orphan_groups
                    .iter()
                    .map(|(stream, count)| format!("{stream}:{count}"))
                    .collect::<Vec<_>>()
                    .join(",");
                (report.visible_count, groups)
            })
    } else {
        verify_visible_history(&db, &store, read_only, deadline)
            .await
            .map(|report| (report.visible_count, String::new()))
    };
    db.close()
        .await
        .map_err(|error| verify_error(format!("close database: {error}")))?;
    let (visible_count, groups) = outcome.map_err(verify_error)?;
    println!(
        "verify ok: read_only={} visible_count={} orphan_groups={}",
        read_only, visible_count, groups
    );
    Ok(())
}

fn verify_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage verify: {message}"))
}

/// Read the operator receipt from an already-open file descriptor.
///
/// Read regular files from the start without closing or repositioning the
/// caller's descriptor. Reject unreadable evidence before writing recovery.
pub(crate) fn read_evidence_fd(fd: i32) -> Result<Vec<u8>, MegaError> {
    if fd < 0 {
        return Err(recovery_error("evidence fd cannot be opened"));
    }
    #[cfg(target_os = "macos")]
    let path = format!("/dev/fd/{fd}");
    #[cfg(not(target_os = "macos"))]
    let path = format!("/proc/self/fd/{fd}");
    let unavailable = |_| recovery_error("evidence fd cannot be opened");
    let file = std::fs::File::open(path).map_err(unavailable)?;
    // Darwin's /dev/fd duplicates the open file description, including its offset.
    #[cfg(target_os = "macos")]
    if file.metadata().map_err(unavailable)?.is_file() {
        use std::os::unix::fs::FileExt;

        let mut buf = Vec::new();
        let mut chunk = [0; 8192];
        while buf.len() <= RECOVERY_EVIDENCE_MAX_BYTES {
            let size = chunk.len().min(RECOVERY_EVIDENCE_MAX_BYTES + 1 - buf.len());
            match file.read_at(&mut chunk[..size], buf.len() as u64) {
                Ok(0) => return Ok(buf),
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(err) => return Err(unavailable(err)),
            }
        }
        return Err(recovery_error("evidence is larger than the receipt bound"));
    }
    let mut buf = Vec::new();
    file.take(u64::try_from(RECOVERY_EVIDENCE_MAX_BYTES).unwrap_or(u64::MAX) + 1)
        .read_to_end(&mut buf)
        .map_err(unavailable)?;
    if buf.len() > RECOVERY_EVIDENCE_MAX_BYTES {
        return Err(recovery_error("evidence is larger than the receipt bound"));
    }
    Ok(buf)
}

pub(crate) fn parse_digest_hex(text: &str) -> Result<[u8; 32], MegaError> {
    if text.len() != 64
        || !text
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Err(recovery_error("digest is not 32 lowercase hex bytes"));
    }
    let mut digest = [0u8; 32];
    for (index, byte) in digest.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&text[index * 2..index * 2 + 2], 16)
            .map_err(|_| recovery_error("digest is not 32 lowercase hex bytes"))?;
    }
    Ok(digest)
}

async fn record_recovery(ctx: CommandContext, args: &ArgMatches) -> MegaResult {
    let maintenance_id = args
        .get_one::<String>("maintenance-id")
        .cloned()
        .ok_or_else(|| recovery_error("--maintenance-id is required"))?;
    let fd = args
        .get_one::<i32>("evidence-fd")
        .copied()
        .ok_or_else(|| recovery_error("--evidence-fd is required"))?;
    let source_digest = parse_digest_hex(
        args.get_one::<String>("source-digest")
            .ok_or_else(|| recovery_error("--source-digest is required"))?,
    )?;
    let db_backup_digest = parse_digest_hex(
        args.get_one::<String>("db-backup-digest")
            .ok_or_else(|| recovery_error("--db-backup-digest is required"))?,
    )?;
    let object_backup_digest = parse_digest_hex(
        args.get_one::<String>("object-backup-digest")
            .ok_or_else(|| recovery_error("--object-backup-digest is required"))?,
    )?;
    let evidence = read_evidence_fd(fd)?;
    let source = ctx.config_summary.as_ref().map(|summary| summary.source);
    let config = require_config(ctx, "traces storage record-recovery")?;
    named_config_for_begin(source).map_err(|_| recovery_error("configuration was not named"))?;
    let db = postgres_connection(&config.database).await?;
    let recorded = record_typed_recovery(
        &db,
        RecoveryInput {
            maintenance_id: &maintenance_id,
            evidence: &evidence,
            source_digest: &source_digest,
            db_backup_digest: &db_backup_digest,
            object_backup_digest: &object_backup_digest,
        },
    )
    .await;
    db.close()
        .await
        .map_err(|error| recovery_error(format!("close database: {error}")))?;
    let record = recorded.map_err(recovery_error)?;
    println!(
        "record-recovery ok: maintenance_id={} state=ready visible_count={}",
        record.maintenance_id, record.visible_count
    );
    Ok(())
}

fn recovery_error(message: impl std::fmt::Display) -> MegaError {
    MegaError::cli_exit(1, format!("traces storage record-recovery: {message}"))
}
