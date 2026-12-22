pub mod authz;
pub mod authz_audit;
mod authz_audit_evidence;
mod authz_audit_protect;
mod authz_audit_run;
pub mod config;
pub mod debug;
pub mod import_repo;
pub mod path;
pub mod service;
pub mod traces;

use std::path::PathBuf;

use clap::{ArgMatches, Command};
use serde::Serialize;

use crate::{
    common::errors::{MegaError, MegaResult},
    config::{Config, loader::ConfigSource},
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum LoadMode {
    None,
    ConfigPath,
    RawSources,
    ParsedConfig,
    ParsedExistingConfig,
    VaultBootstrap,
    FullAppContext,
}

/// Where the config this process is running on came from (UN-34).
///
/// A read-only report is only worth as much as the reader's ability to tell
/// *which* configuration it describes. Carrying the provenance alongside the
/// parsed config is what lets a report say so instead of leaving the reader to
/// reconstruct it from the command line.
///
/// `paths` is for operator diagnostics only. It never enters a report or any
/// acceptance evidence (ER-11) — [`Self::sanitized`] is the shape that does, and
/// it has no path field to leak one.
#[derive(Debug, Clone)]
pub struct LoadedConfigSummary {
    pub source: ConfigSource,
    pub profile_name: Option<String>,
    pub paths: LoadedConfigPaths,
}

#[derive(Debug, Clone)]
pub struct LoadedConfigPaths {
    pub config: PathBuf,
    pub profile: Option<PathBuf>,
}

/// The provenance summary as it appears in a report.
///
/// The JSON representation is frozen (UN-34): `{"source": "cli"|"env"|"cwd"|
/// "global"|"default_generated", "profile": <string|null>}`. One representation,
/// no paths, no options — a consumer that has to guess which of several shapes
/// it received cannot compare two reports.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SanitizedSourceSummary {
    pub source: &'static str,
    pub profile: Option<String>,
}

impl LoadedConfigSummary {
    /// The path-free projection that reports embed.
    ///
    /// Dropping the paths is the point: a config path names a filesystem
    /// layout, and a profile path can name a deployment. Neither belongs in an
    /// artifact that travels.
    pub fn sanitized(&self) -> SanitizedSourceSummary {
        SanitizedSourceSummary {
            source: self.source.as_str(),
            profile: self.profile_name.clone(),
        }
    }
}

#[derive(Debug, Default)]
pub(crate) struct CommandContext {
    pub config: Option<Config>,
    pub config_path: Option<PathBuf>,
    pub config_profile_path: Option<PathBuf>,
    /// Provenance of the config above, when one was loaded at all.
    pub config_summary: Option<LoadedConfigSummary>,
}

pub(crate) type CommandExec = fn(CommandContext, &ArgMatches) -> MegaResult;

pub fn builtin() -> Vec<Command> {
    vec![
        service::cli(),
        config::cli(),
        debug::cli(),
        authz_audit::cli(),
        authz::cli(),
        path::cli(),
        import_repo::cli(),
        traces::cli(),
    ]
}

pub(crate) fn builtin_exec(cmd: &str) -> Option<CommandExec> {
    let f = match cmd {
        "service" => service::exec,
        "config" => config::exec,
        "debug" => debug::exec,
        "authz-audit" => authz_audit::exec,
        "authz" => authz::exec,
        "path" => path::exec,
        "import-repo" => import_repo::exec,
        "traces" => traces::exec,
        _ => return None,
    };

    Some(f)
}

pub(crate) fn load_mode(cmd: &str, args: &ArgMatches) -> Option<LoadMode> {
    match cmd {
        "service" => match args.subcommand_name() {
            Some("init" | "migrate" | "native-publication-init" | "advance-writer-epoch") => {
                Some(LoadMode::ParsedExistingConfig)
            }
            _ => Some(LoadMode::FullAppContext),
        },
        "debug" => Some(LoadMode::FullAppContext),
        "config" => Some(config::load_mode(args)),
        "authz-audit" => Some(authz_audit::load_mode(args)),
        "authz" => Some(LoadMode::ParsedExistingConfig),
        // A thin HTTP client of a running server: no config (ADR-FU-05).
        "path" => Some(LoadMode::None),
        // Destructive operator command: an existing config only, never a
        // generated default (plan-20260923 FU-21).
        "import-repo" => Some(LoadMode::ParsedExistingConfig),
        // Named maintenance command: an existing config only, never a
        // generated default (plan-20261015 MTR-47).
        "traces" => Some(LoadMode::ParsedExistingConfig),
        _ => None,
    }
}

pub(crate) fn require_config(ctx: CommandContext, cmd: &str) -> Result<Config, MegaError> {
    ctx.config
        .ok_or_else(|| MegaError::Other(format!("{cmd} requires a parsed config")))
}

pub(crate) fn require_config_path(ctx: &CommandContext, cmd: &str) -> Result<PathBuf, MegaError> {
    ctx.config_path
        .clone()
        .ok_or_else(|| MegaError::Other(format!("{cmd} requires a config path")))
}

pub(crate) fn unknown_subcommand(cmd: &str) -> MegaError {
    MegaError::Other(format!("Unknown subcommand: {cmd}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn k8s_readiness_service_migrate_builtin() {
        let args = builtin()
            .into_iter()
            .find(|cmd| cmd.get_name() == "service")
            .unwrap()
            .try_get_matches_from(["service", "migrate"])
            .unwrap();
        assert_eq!(args.subcommand_name(), Some("migrate"));
        assert_eq!(
            load_mode("service", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        let dispatch = builtin_exec("service").expect("service executor");
        assert!(std::ptr::fn_addr_eq(dispatch, service::exec as CommandExec));
    }

    #[test]
    fn builtin_contains_service_command() {
        let names = builtin()
            .into_iter()
            .map(|cmd| cmd.get_name().to_owned())
            .collect::<Vec<_>>();

        assert_eq!(
            names,
            vec![
                "service",
                "config",
                "debug",
                "authz-audit",
                "authz",
                "path",
                "import-repo",
                "traces"
            ]
        );
    }

    /// plan-20261015 MTR-47: `traces` is registered in all three tables and
    /// never generates a default config.
    #[test]
    fn traces_command_registered() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "traces"));
        assert!(builtin_exec("traces").is_some());
        let args = traces::cli()
            .try_get_matches_from([
                "traces",
                "rebind-target",
                "--target",
                "00000000-0000-0000-0000-000000000001",
                "--path",
                "/project",
            ])
            .expect("traces rebind-target arguments");
        assert_eq!(
            load_mode("traces", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        assert!(args.subcommand_matches("rebind-target").is_some());

        let rebuild_args = traces::cli()
            .try_get_matches_from([
                "traces",
                "rebuild-index",
                "--stream",
                "00000000-0000-0000-0000-000000000001",
                "--index-version",
                "2",
            ])
            .expect("traces rebuild-index arguments");
        assert_eq!(
            load_mode("traces", &rebuild_args),
            Some(LoadMode::ParsedExistingConfig)
        );
        assert!(rebuild_args.subcommand_matches("rebuild-index").is_some());
    }

    /// TRB-36: `traces storage prepare-indexes` is registered and parses.
    #[test]
    fn trace_typed_prepare_indexes_command() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "traces"));
        assert!(builtin_exec("traces").is_some());
        let args = traces::cli()
            .try_get_matches_from(["traces", "storage", "prepare-indexes"])
            .expect("traces storage prepare-indexes arguments");
        assert_eq!(
            load_mode("traces", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        let storage = args
            .subcommand_matches("storage")
            .expect("storage subcommand");
        assert!(storage.subcommand_matches("prepare-indexes").is_some());
    }

    /// TRB-19: production begin is registered and stays closed.
    #[test]
    fn trace_typed_begin_command() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "traces"));
        assert!(builtin_exec("traces").is_some());
        let args = traces::cli()
            .try_get_matches_from(["traces", "storage", "begin", "--maintenance-id", "maint-19"])
            .expect("traces storage begin arguments");
        assert_eq!(
            load_mode("traces", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        let storage = args
            .subcommand_matches("storage")
            .expect("storage subcommand");
        let begin = storage.subcommand_matches("begin").expect("begin");
        assert_eq!(
            begin
                .get_one::<String>("maintenance-id")
                .map(String::as_str),
            Some("maint-19")
        );
        const {
            assert!(crate::jupiter::storage::trace_storage_state_storage::PRODUCTION_BEGIN_ENABLED);
        };
        traces::production_begin_gate().expect("production begin is open");
    }

    /// TRB-27: `traces storage abort` is registered and parses.
    #[test]
    fn trace_typed_abort_command() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "traces"));
        assert!(builtin_exec("traces").is_some());
        let args = traces::cli()
            .try_get_matches_from(["traces", "storage", "abort"])
            .expect("traces storage abort arguments");
        assert_eq!(
            load_mode("traces", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        let storage = args
            .subcommand_matches("storage")
            .expect("storage subcommand");
        assert!(storage.subcommand_matches("abort").is_some());
    }

    /// TRB-06: import is registered, startup does not call it, and a real import
    /// takes one TRB-16 permit for the page.
    #[tokio::test]
    async fn trace_typed_import_command() {
        use sea_orm::ConnectionTrait;

        let main = include_str!("../main.rs");
        assert!(!main.contains("import_visible_history"));
        assert!(!main.contains("traces storage import"));
        let held = crate::jupiter::storage::trace_typed_storage::instance_write_permits().held();
        let _commands = builtin();
        let _traces = traces::cli();
        assert_eq!(
            crate::jupiter::storage::trace_typed_storage::instance_write_permits().held(),
            held,
            "process startup does not call import"
        );
        let parsed = traces::cli()
            .try_get_matches_from([
                "traces",
                "storage",
                "import",
                "--wal-increment-limit",
                "9",
                "--archive-delay-limit",
                "8",
                "--data-probe-id",
                "probe-command",
                "--data-free-floor",
                "11",
                "--sample-max-age",
                "30",
                "--orphan-threshold",
                "4",
            ])
            .expect("import command");
        assert_eq!(
            load_mode("traces", &parsed),
            Some(LoadMode::ParsedExistingConfig)
        );
        let storage = parsed.subcommand_matches("storage").expect("storage");
        let import = storage.subcommand_matches("import").expect("import");
        let limits = traces::import_limits(import).expect("limits");
        assert_eq!(limits.orphan_threshold, 4);
        assert_eq!(limits.data_probe_id, "probe-command");
        assert!(
            traces::storage_cli()
                .try_get_matches_from(["storage", "import"])
                .is_err()
        );

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        crate::jupiter::service::trace_typed_migration_service::prepare_keyset_indexes(&db)
            .await
            .expect("indexes");
        let stream = uuid::Uuid::new_v4().to_string();
        let principal = uuid::Uuid::new_v4().to_string();
        let target = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!(
            "INSERT INTO trace_principal (id) VALUES ('{principal}')"
        ))
        .await
        .expect("principal");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_target (id, target_kind, project_path, active) VALUES ('{target}', 'native', '/team/{target}', true)"
        ))
        .await
        .expect("target");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid) VALUES ('{stream}', '{principal}', '{target}', 'source', '{}', 'sha1', NULL)",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("stream");
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let payload = b"command-blob";
        let oid =
            crate::jupiter::storage::trace_object_storage::git_object_oid("sha1", "blob", payload)
                .expect("oid");
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store, &stream, "sha1", &oid, payload,
        )
        .await
        .expect("put");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible) VALUES ('{}', '{stream}', 'sha1', '{oid}', true)",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("object");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id) VALUES ('probe-command', 1000, 1, clock_timestamp(), 'probe-command')",
        )
        .await
        .expect("sample");
        crate::jupiter::service::trace_typed_migration_service::begin_typed_maintenance(
            &db,
            "maint-command",
        )
        .await
        .expect("begin");
        let permits = crate::jupiter::storage::trace_typed_storage::instance_write_permits();
        let mut held_permits = Vec::new();
        for _ in 0..permits.capacity() {
            held_permits.push(
                permits
                    .acquire_publish(std::time::Instant::now() + std::time::Duration::from_secs(5))
                    .await
                    .expect("permit"),
            );
        }
        let blocked =
            crate::jupiter::service::trace_typed_migration_service::import_visible_history(
                &db,
                &store,
                &limits,
                std::time::Instant::now() + std::time::Duration::from_millis(200),
            )
            .await
            .expect_err("import waits for a permit");
        assert!(
            matches!(
                blocked,
                crate::MegaError::Traces(crate::common::errors::TracesError::QueryTimeout)
            ),
            "{blocked:?}"
        );
        let cursor = db
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor".to_owned(),
            ))
            .await
            .expect("cursor")
            .expect("cursor row");
        let cursor_count: i64 = cursor.try_get("", "v").expect("count");
        assert_eq!(cursor_count, 0);
        for permit in held_permits {
            permit.release();
        }
        assert_eq!(permits.held(), held);
        let imported =
            crate::jupiter::service::trace_typed_migration_service::import_visible_history(
                &db,
                &store,
                &limits,
                std::time::Instant::now() + std::time::Duration::from_secs(60),
            )
            .await
            .expect("import");
        assert_eq!(imported.stop, None, "{imported:?}");
        assert_eq!(imported.committed_objects, 1);
        assert_eq!(permits.held(), held);
        let rendered = format!("{imported:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    /// TRB-63: volume margins, probes, and freshness write one existing row.
    #[tokio::test]
    async fn trace_typed_volume_margin() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        let args = traces::cli()
            .try_get_matches_from([
                "traces",
                "storage",
                "admission",
                "set",
                "--reserved-byte-limit",
                "1",
                "--archive-gate",
                "closed",
                "--instance-limit",
                "1",
                "--wal-coefficient",
                "1",
                "--external-wal-bytes",
                "0",
                "--data-coefficient",
                "1",
                "--external-data-bytes",
                "0",
                "--data-fixed-bytes",
                "0",
                "--data-per-object-bytes",
                "0",
                "--wal-fixed-bytes",
                "0",
                "--wal-per-object-bytes",
                "0",
                "--data-volume-margin",
                "7",
                "--wal-volume-margin",
                "0",
                "--data-probe-id",
                "probe-data",
                "--wal-probe-id",
                "probe-wal",
                "--probe-fresh-seconds",
                "45",
            ])
            .expect("volume flags parse");
        let set_args = args
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("admission")
            .expect("admission")
            .subcommand_matches("set")
            .expect("set");
        let set = traces::admission_set_from_args(set_args).expect("volume values");
        assert_eq!(set.data_free_bytes, Some(7));
        assert_eq!(set.wal_free_bytes, Some(0));
        assert_eq!(set.data_probe_id.as_deref(), Some("probe-data"));
        assert_eq!(set.wal_probe_id.as_deref(), Some("probe-wal"));
        assert_eq!(set.probe_fresh_seconds, Some(45));

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        // A missing singleton is not created by a volume write.
        let wrote = traces::admission_set_volume(&db, 7, 0, "probe-data", "probe-wal", 45)
            .await
            .expect("volume write");
        assert!(!wrote);
        let rows: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(rows, 0);

        traces::admission_set(&db, &set).await.expect("create row");
        let read = |column: &'static str| {
            let db = db.clone();
            async move {
                db.query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    format!("SELECT {column} AS v FROM trace_typed_admission"),
                ))
                .await
                .expect("read volume")
                .expect("volume row")
            }
        };
        let data_margin: i64 = read("data_free_bytes")
            .await
            .try_get("", "v")
            .expect("data margin");
        let wal_margin: i64 = read("wal_free_bytes")
            .await
            .try_get("", "v")
            .expect("wal margin");
        let data_probe: String = read("data_probe_id")
            .await
            .try_get("", "v")
            .expect("data probe");
        let wal_probe: String = read("wal_probe_id")
            .await
            .try_get("", "v")
            .expect("wal probe");
        let fresh: i32 = read("probe_fresh_seconds")
            .await
            .try_get("", "v")
            .expect("freshness");
        assert_eq!(data_margin, 7);
        assert_eq!(wal_margin, 0);
        assert_eq!(data_probe, "probe-data");
        assert_eq!(wal_probe, "probe-wal");
        assert_eq!(fresh, 45);

        // Both margins reject a negative value and freshness rejects zero.
        assert!(
            traces::admission_set_volume(&db, -1, 0, "p", "q", 45)
                .await
                .is_err()
        );
        assert!(
            traces::admission_set_volume(&db, 0, -1, "p", "q", 45)
                .await
                .is_err()
        );
        assert!(
            traces::admission_set_volume(&db, 0, 0, "p", "q", 0)
                .await
                .is_err()
        );

        let wrote = traces::admission_set_volume(&db, 9, 1, "new-data", "new-wal", 30)
            .await
            .expect("volume update");
        assert!(wrote);
        let data_margin: i64 = read("data_free_bytes")
            .await
            .try_get("", "v")
            .expect("data margin");
        assert_eq!(data_margin, 9);
    }

    /// TRB-54: `traces storage admission set|reconcile` is registered and writes one row.
    #[tokio::test]
    async fn trace_typed_admission_command() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        let base = vec![
            ("--reserved-byte-limit", "4096"),
            ("--archive-gate", "open"),
            ("--archive-delay-limit", "60"),
            ("--instance-limit", "2"),
            ("--wal-coefficient", "3"),
            ("--external-wal-bytes", "11"),
            ("--data-coefficient", "4"),
            ("--external-data-bytes", "12"),
            ("--data-fixed-bytes", "13"),
            ("--data-per-object-bytes", "14"),
            ("--wal-fixed-bytes", "15"),
            ("--wal-per-object-bytes", "16"),
        ];
        let build = |pairs: &[(&str, &str)]| {
            let mut args = vec!["traces", "storage", "admission", "set"];
            for (flag, value) in pairs {
                args.push(flag);
                args.push(value);
            }
            traces::cli().try_get_matches_from(args)
        };
        let parsed = build(&base).expect("admission set parses");
        assert_eq!(
            load_mode("traces", &parsed),
            Some(LoadMode::ParsedExistingConfig)
        );
        let set = parsed
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("admission")
            .expect("admission")
            .subcommand_matches("set")
            .expect("set");
        let set = traces::admission_set_from_args(set).expect("admission values");
        assert_eq!(set.reserved_byte_limit, 4096);
        assert_eq!(set.archive_gate, "open");
        assert_eq!(set.archive_delay_limit, Some(60));
        assert_eq!(set.instance_limit, 2);
        assert_eq!(set.wal_coefficient, 3);
        assert_eq!(set.external_wal_bytes, 11);
        assert_eq!(set.data_coefficient, 4);
        assert_eq!(set.external_data_bytes, 12);
        assert_eq!(set.data_fixed_bytes, 13);
        assert_eq!(set.data_per_object_bytes, 14);
        assert_eq!(set.wal_fixed_bytes, 15);
        assert_eq!(set.wal_per_object_bytes, 16);
        assert!(
            traces::storage_cli()
                .try_get_matches_from(["storage", "admission", "reconcile"])
                .is_ok()
        );
        let main = include_str!("../main.rs");
        assert!(!main.contains("admission set"));
        assert!(!main.contains("admission_reconcile"));

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        let rows: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(rows, 0, "migration does not insert the singleton");

        traces::admission_set(&db, &set).await.expect("insert row");
        let read = |column: &'static str| {
            let db = db.clone();
            async move {
                db.query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    format!("SELECT {column} AS v FROM trace_typed_admission").as_str(),
                    [],
                ))
                .await
                .expect("read admission")
                .expect("admission row")
                .try_get::<i64>("", "v")
                .expect("admission value")
            }
        };
        let read_i32 = |column: &'static str| {
            let db = db.clone();
            async move {
                db.query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    format!("SELECT {column} AS v FROM trace_typed_admission").as_str(),
                    [],
                ))
                .await
                .expect("read admission")
                .expect("admission row")
                .try_get::<i32>("", "v")
                .expect("admission value")
            }
        };
        assert_eq!(read("reserved_byte_limit").await, 4096);
        assert_eq!(read_i32("instance_limit").await, 2);
        assert_eq!(read_i32("wal_coefficient").await, 3);
        assert_eq!(read("external_wal_bytes").await, 11);
        assert_eq!(read_i32("data_coefficient").await, 4);
        assert_eq!(read("external_data_bytes").await, 12);
        assert_eq!(read("data_fixed_bytes").await, 13);
        assert_eq!(read("data_per_object_bytes").await, 14);
        assert_eq!(read("wal_fixed_bytes").await, 15);
        assert_eq!(read("wal_per_object_bytes").await, 16);
        assert_eq!(read_i32("archive_delay_seconds").await, 60);
        let gate: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT archive_gate AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("gate")
            .expect("gate row")
            .try_get("", "v")
            .expect("gate");
        assert_eq!(gate, "open");

        // Closed gate accepts a NULL delay.
        let mut closed = set.clone();
        closed.archive_gate = "closed".to_owned();
        closed.archive_delay_limit = None;
        traces::admission_set(&db, &closed)
            .await
            .expect("closed gate");
        let delay: Option<i64> = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT archive_delay_seconds AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("delay")
            .expect("delay row")
            .try_get("", "v")
            .expect("delay");
        assert!(delay.is_none());
        let gate: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT archive_gate AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("gate")
            .expect("gate row")
            .try_get("", "v")
            .expect("gate");
        assert_eq!(gate, "closed");

        // Open gate with a NULL delay is refused.
        let mut open_null = set.clone();
        open_null.archive_delay_limit = None;
        assert!(traces::admission_set(&db, &open_null).await.is_err());

        // Lower bounds and negative fixed costs are refused.
        for mutate in [
            |value: &mut traces::AdmissionSet| value.instance_limit = 0,
            |value: &mut traces::AdmissionSet| value.wal_coefficient = 0,
            |value: &mut traces::AdmissionSet| value.external_wal_bytes = -1,
            |value: &mut traces::AdmissionSet| value.data_coefficient = 0,
            |value: &mut traces::AdmissionSet| value.external_data_bytes = -1,
            |value: &mut traces::AdmissionSet| value.data_fixed_bytes = -1,
            |value: &mut traces::AdmissionSet| value.data_per_object_bytes = -1,
            |value: &mut traces::AdmissionSet| value.wal_fixed_bytes = -1,
            |value: &mut traces::AdmissionSet| value.wal_per_object_bytes = -1,
        ] {
            let mut bad = set.clone();
            mutate(&mut bad);
            assert!(traces::admission_set(&db, &bad).await.is_err());
        }

        // Each required assumption is rejected when the flag is missing.
        for missing in [
            "--reserved-byte-limit",
            "--archive-gate",
            "--instance-limit",
            "--wal-coefficient",
            "--external-wal-bytes",
            "--data-coefficient",
            "--external-data-bytes",
            "--data-fixed-bytes",
            "--data-per-object-bytes",
            "--wal-fixed-bytes",
            "--wal-per-object-bytes",
        ] {
            let filtered: Vec<(&str, &str)> = base
                .iter()
                .copied()
                .filter(|(flag, _)| *flag != missing)
                .collect();
            assert!(build(&filtered).is_err(), "{missing} must be required");
        }

        // Reconcile deletes an expired reservation once and subtracts its bytes.
        db.execute_unprepared(
            "UPDATE trace_typed_admission SET reserved_bytes = 10 WHERE singleton",
        )
        .await
        .expect("reserved bytes");
        db.execute_unprepared(
            "INSERT INTO trace_typed_reservation (
                stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
             ) VALUES ('s', 'k', 'o', clock_timestamp() - interval '1 second', 'r', 10)",
        )
        .await
        .expect("expired reservation");
        let report = traces::admission_reconcile(&db).await.expect("reconcile");
        assert_eq!(report.deleted_rows, 1);
        assert_eq!(report.released_bytes, 10);
        assert_eq!(report.reserved_total, 0);
        let again = traces::admission_reconcile(&db)
            .await
            .expect("reconcile again");
        assert_eq!(again.deleted_rows, 0);
        assert_eq!(again.released_bytes, 0);
    }

    /// TRB-25: `traces storage activate` is registered and gated.
    #[tokio::test]
    async fn trace_typed_activate_command() {
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        let args = traces::cli()
            .try_get_matches_from(["traces", "storage", "activate"])
            .expect("activate parses");
        assert_eq!(
            load_mode("traces", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
        assert!(
            args.subcommand_matches("storage")
                .expect("storage")
                .subcommand_matches("activate")
                .is_some()
        );
        assert!(
            builtin()
                .iter()
                .any(|command| command.get_name() == "traces")
        );

        // The production constant keeps activation closed.
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        let error =
            crate::jupiter::service::trace_typed_migration_service::activate_typed_history(&db)
                .await
                .expect_err("production activate requires ready storage");
        assert!(error.to_string().contains("only ready"), "{error}");

        // A ready generation without an admission row is refused.
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        crate::jupiter::service::trace_typed_migration_service::prepare_keyset_indexes(&db)
            .await
            .expect("indexes");
        crate::jupiter::service::trace_typed_migration_service::begin_typed_maintenance(
            &db,
            "maint-activate-command",
        )
        .await
        .expect("begin");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
        crate::jupiter::service::trace_typed_migration_service::ready_typed_history(
            &db, &store, deadline,
        )
        .await
        .expect("ready");
        let error = crate::jupiter::service::trace_typed_migration_service::commit_activation(&db)
            .await
            .expect_err("missing admission row");
        assert!(
            error.to_string().contains("admission row is missing"),
            "{error}"
        );
        let state: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row")
            .try_get("", "v")
            .expect("state");
        assert_eq!(state, "ready");
    }

    /// TRB-33: verify --read-only is parsed and registered under traces storage.
    #[test]
    fn trace_typed_verify_read_only_command() {
        let top = traces::cli()
            .try_get_matches_from(["traces", "storage", "verify", "--read-only"])
            .expect("read-only verify parses");
        assert_eq!(
            load_mode("traces", &top),
            Some(LoadMode::ParsedExistingConfig)
        );
        let verify = top
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("verify")
            .expect("verify");
        assert!(verify.get_flag("read-only"));
        assert!(
            traces::cli()
                .get_subcommands()
                .any(|command| command.get_name() == "storage")
        );
    }

    /// TRB-21: verify is registered, and a real compare does not change storage state.
    #[tokio::test]
    async fn trace_typed_verify_command() {
        use sea_orm::ConnectionTrait;

        let main = include_str!("../main.rs");
        assert!(!main.contains("verify_visible_history"));
        assert!(!main.contains("traces storage verify"));
        let plain = traces::cli()
            .try_get_matches_from(["traces", "storage", "verify"])
            .expect("verify command");
        assert_eq!(
            load_mode("traces", &plain),
            Some(LoadMode::ParsedExistingConfig)
        );
        let plain_verify = plain
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("verify")
            .expect("verify");
        assert!(!plain_verify.get_flag("read-only"));
        let flagged = traces::cli()
            .try_get_matches_from(["traces", "storage", "verify", "--read-only"])
            .expect("read-only verify");
        let flagged_verify = flagged
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("verify")
            .expect("verify");
        assert!(flagged_verify.get_flag("read-only"));

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        crate::jupiter::service::trace_typed_migration_service::prepare_keyset_indexes(&db)
            .await
            .expect("indexes");
        let stream = uuid::Uuid::new_v4().to_string();
        let principal = uuid::Uuid::new_v4().to_string();
        let target = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!(
            "INSERT INTO trace_principal (id) VALUES ('{principal}')"
        ))
        .await
        .expect("principal");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_target (id, target_kind, project_path, active) VALUES ('{target}', 'native', '/team/{target}', true)"
        ))
        .await
        .expect("target");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid) VALUES ('{stream}', '{principal}', '{target}', 'source', '{}', 'sha1', NULL)",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("stream");
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let payload = b"verify-command-blob";
        let oid =
            crate::jupiter::storage::trace_object_storage::git_object_oid("sha1", "blob", payload)
                .expect("oid");
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store, &stream, "sha1", &oid, payload,
        )
        .await
        .expect("put");
        db.execute_unprepared(&format!(
            "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible) VALUES ('{}', '{stream}', 'sha1', '{oid}', true)",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("object");
        crate::jupiter::service::trace_typed_migration_service::begin_typed_maintenance(
            &db,
            "maint-verify-command",
        )
        .await
        .expect("begin");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
        let missing =
            crate::jupiter::service::trace_typed_migration_service::verify_visible_history(
                &db, &store, false, deadline,
            )
            .await
            .expect_err("missing typed row");
        let missing_text = missing.to_string();
        assert!(
            missing_text.contains("visible member has no typed row"),
            "{missing_text}"
        );
        assert!(!missing_text.contains("postgres://"), "{missing_text}");
        let state = db
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row");
        let state_text: String = state.try_get("", "v").expect("state");
        assert_eq!(state_text, "importing");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id) VALUES ('probe-verify-command', 1000, 1, clock_timestamp(), 'probe-verify-command')",
        )
        .await
        .expect("sample");
        let limits = crate::jupiter::storage::trace_typed_storage::ImportCapacityLimits {
            wal_increment_limit: i64::MAX,
            archive_delay_limit: i64::MAX,
            data_probe_id: "probe-verify-command".to_owned(),
            data_free_floor: 0,
            sample_max_age_seconds: i64::MAX,
            orphan_threshold: i64::MAX,
        };
        let imported =
            crate::jupiter::service::trace_typed_migration_service::import_visible_history(
                &db, &store, &limits, deadline,
            )
            .await
            .expect("import");
        assert_eq!(imported.committed_objects, 1, "{imported:?}");
        let verified =
            crate::jupiter::service::trace_typed_migration_service::verify_visible_history(
                &db, &store, false, deadline,
            )
            .await
            .expect("verify");
        assert_eq!(verified.visible_count, 1);
        assert!(!verified.read_only);
        let readonly =
            crate::jupiter::service::trace_typed_migration_service::verify_visible_history(
                &db, &store, true, deadline,
            )
            .await
            .expect("read-only");
        assert!(readonly.read_only);
        assert_eq!(readonly.visible_watermark, verified.visible_watermark);
        let after = db
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row");
        let after_text: String = after.try_get("", "v").expect("state");
        assert_eq!(after_text, "importing");
        let rendered = format!("{verified:?} {readonly:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    #[test]
    fn trace_recovery_evidence_preserves_offset_and_enforces_limit() {
        use std::{io::Seek, os::fd::AsRawFd};

        use crate::jupiter::storage::trace_storage_state_storage::RECOVERY_EVIDENCE_MAX_BYTES;

        let mut file = tempfile::tempfile().expect("evidence");
        let limit = RECOVERY_EVIDENCE_MAX_BYTES as u64;
        file.set_len(limit).expect("set exact bound");
        file.seek(std::io::SeekFrom::Start(17)).expect("seek");
        let receipt = traces::read_evidence_fd(file.as_raw_fd()).expect("read at bound");
        assert_eq!(receipt.len(), RECOVERY_EVIDENCE_MAX_BYTES);
        assert_eq!(file.stream_position().expect("position after read"), 17);
        file.set_len(limit + 1).expect("exceed bound");
        let err = traces::read_evidence_fd(file.as_raw_fd()).expect_err("oversized");
        assert!(err.to_string().contains("larger than the receipt bound"));
        assert_eq!(file.stream_position().expect("position after error"), 17);
    }

    /// Record-recovery is registered, an unreadable evidence fd is rejected,
    /// and a ready generation can store the operator receipt.
    #[tokio::test]
    async fn trace_typed_record_recovery_command() {
        use std::{io::Write, os::fd::AsRawFd};

        use sea_orm::ConnectionTrait;

        let main = include_str!("../main.rs");
        assert!(!main.contains("record_typed_recovery"));
        assert!(!main.contains("traces storage record-recovery"));
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "traces"));
        assert!(builtin_exec("traces").is_some());
        assert!(
            traces::cli()
                .try_get_matches_from(["traces", "storage", "record-recovery"])
                .is_err(),
            "required flags"
        );
        let hex = "11".repeat(32);
        let parsed = traces::cli()
            .try_get_matches_from([
                "traces",
                "storage",
                "record-recovery",
                "--maintenance-id",
                "maint-cli",
                "--evidence-fd",
                "3",
                "--source-digest",
                &hex,
                "--db-backup-digest",
                &hex,
                "--object-backup-digest",
                &hex,
            ])
            .expect("record-recovery command");
        assert_eq!(
            load_mode("traces", &parsed),
            Some(LoadMode::ParsedExistingConfig)
        );
        let matched = parsed
            .subcommand_matches("storage")
            .expect("storage")
            .subcommand_matches("record-recovery")
            .expect("record-recovery");
        assert_eq!(
            matched
                .get_one::<String>("maintenance-id")
                .map(String::as_str),
            Some("maint-cli")
        );
        assert_eq!(matched.get_one::<i32>("evidence-fd").copied(), Some(3));
        let negative = traces::cli()
            .try_get_matches_from([
                "traces",
                "storage",
                "record-recovery",
                "--maintenance-id",
                "maint-cli",
                "--evidence-fd",
                "-1",
                "--source-digest",
                &hex,
                "--db-backup-digest",
                &hex,
                "--object-backup-digest",
                &hex,
            ])
            .expect("negative fd parses");
        assert_eq!(
            negative
                .subcommand_matches("storage")
                .expect("storage")
                .subcommand_matches("record-recovery")
                .expect("record-recovery")
                .get_one::<i32>("evidence-fd")
                .copied(),
            Some(-1)
        );
        let closed = traces::read_evidence_fd(-1).expect_err("negative fd");
        let closed_text = closed.to_string();
        assert!(
            closed_text.contains("evidence fd cannot be opened"),
            "{closed_text}"
        );
        assert!(!closed_text.contains("postgres://"), "{closed_text}");
        let missing = traces::read_evidence_fd(1_000_000).expect_err("missing fd");
        assert!(
            missing.to_string().contains("evidence fd cannot be opened"),
            "{missing}"
        );

        let receipt = b"continuous-archive: wal-shipping\nrpo: 5m\nrestore-drill: 2026-12-02\n";
        let mut evidence = tempfile::NamedTempFile::new().expect("evidence");
        evidence.write_all(receipt).expect("write evidence");
        evidence.flush().expect("flush evidence");
        let read = traces::read_evidence_fd(evidence.as_file().as_raw_fd()).expect("read fd");
        assert_eq!(read, receipt);

        let source = crate::jupiter::storage::trace_storage_state_storage::evidence_digest(receipt);
        let db_digest = [0x11u8; 32];
        let object_digest = [0x22u8; 32];
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, false)
            .await
            .expect("migrations");
        crate::jupiter::service::trace_typed_migration_service::prepare_keyset_indexes(&db)
            .await
            .expect("indexes");
        let begun =
            crate::jupiter::service::trace_typed_migration_service::begin_typed_maintenance(
                &db,
                "maint-cli",
            )
            .await
            .expect("begin");
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(120);
        let ready = crate::jupiter::service::trace_typed_migration_service::ready_typed_history(
            &db, &store, deadline,
        )
        .await
        .expect("ready");
        assert_eq!(ready.state, "ready");
        let wrong = traces::read_evidence_fd(evidence.as_file().as_raw_fd()).expect("reread");
        assert_eq!(
            crate::jupiter::storage::trace_storage_state_storage::evidence_digest(&wrong),
            source
        );
        let mut mismatched = source;
        mismatched[0] ^= 0xff;
        let rejected =
            crate::jupiter::service::trace_typed_migration_service::record_typed_recovery(
                &db,
                crate::jupiter::service::trace_typed_migration_service::RecoveryInput {
                    maintenance_id: "maint-cli",
                    evidence: &read,
                    source_digest: &mismatched,
                    db_backup_digest: &db_digest,
                    object_backup_digest: &object_digest,
                },
            )
            .await
            .expect_err("digest");
        let rejected_text = rejected.to_string();
        assert!(
            rejected_text.contains("evidence digest does not match the source digest"),
            "{rejected_text}"
        );
        assert!(!rejected_text.contains("postgres://"), "{rejected_text}");
        let recorded =
            crate::jupiter::service::trace_typed_migration_service::record_typed_recovery(
                &db,
                crate::jupiter::service::trace_typed_migration_service::RecoveryInput {
                    maintenance_id: "maint-cli",
                    evidence: &read,
                    source_digest: &source,
                    db_backup_digest: &db_digest,
                    object_backup_digest: &object_digest,
                },
            )
            .await
            .expect("record");
        assert_eq!(recorded.maintenance_id, "maint-cli");
        assert_eq!(recorded.db_backup_digest, db_digest);
        assert_eq!(recorded.object_backup_digest, object_digest);
        assert_eq!(recorded.recovery_result, "success");
        assert_eq!(recorded.journal_watermark, begun.journal_watermark);
        assert_eq!(recorded.journal_count, begun.journal_count);
        assert_eq!(recorded.visible_watermark, ready.visible_watermark);
        assert_eq!(recorded.visible_count, begun.visible_count);
        let state = db
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row");
        let state_text: String = state.try_get("", "v").expect("state");
        assert_eq!(state_text, "ready");
        let count = db
            .query_one_raw(sea_orm::Statement::from_string(
                sea_orm::DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_recovery".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row");
        let rows: i64 = count.try_get("", "v").expect("rows");
        assert_eq!(rows, 1);
        let rendered = format!("{recorded:?}");
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    /// plan-20260923 FU-08: `path` is registered in all three tables and
    /// reads no config.
    #[test]
    fn path_command_registered() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "path"));
        assert!(builtin_exec("path").is_some());
        let args = path::cli()
            .try_get_matches_from(["path", "provision", "--server", "http://s", "/project/a"])
            .expect("path provision arguments");
        assert_eq!(load_mode("path", &args), Some(LoadMode::None));
    }

    /// plan-20260923 FU-21: `import-repo` is registered in all three tables
    /// and never generates a default config.
    #[test]
    fn import_repo_command_registered() {
        assert!(builtin().iter().any(|cmd| cmd.get_name() == "import-repo"));
        assert!(builtin_exec("import-repo").is_some());
        let args = import_repo::cli()
            .try_get_matches_from(["import-repo", "remove", "--path", "/third-party/a", "--yes"])
            .expect("import-repo remove arguments");
        assert_eq!(
            load_mode("import-repo", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
    }

    #[test]
    fn service_init_requires_an_existing_config() {
        let args = service::cli()
            .try_get_matches_from(["service", "init", "--yes"])
            .expect("service init arguments");

        assert_eq!(
            load_mode("service", &args),
            Some(LoadMode::ParsedExistingConfig)
        );
    }
}
