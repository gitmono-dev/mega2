#![allow(dead_code)]

//! `mega2-core` — the mega2 library.
//!
//! This crate contains all of mega2's logic, including the inlined
//! `orbit_api` contract and `orbit` object-storage implementation.

mod api;
mod api_model;
mod callisto;
pub use crate::callisto::*;
mod ceres;
mod cli;
mod commands;
mod common;
pub mod config;
mod context;
mod contract;
mod jupiter;
pub mod notification;
pub mod orbit;
pub mod orbit_api;
mod server;

/// Internal seam for the read-only ops assembly (UN-30).
///
/// The zero-side-effect proof drives the assembly from the bin IT target
/// without going through the CLI. `authz-audit` (UN-29) is the supported
/// operator surface; this module stays for the black-box before/after proof.
#[doc(hidden)]
pub mod readonly_ops {
    pub use crate::{
        commands::{LoadedConfigPaths, LoadedConfigSummary},
        context::ReadOnlyContext,
        jupiter::storage::ReadOnlyStorage,
    };
}

/// Internal seam for the ImportRepo detach IT (plan-20260923 FU-16): detach
/// without the sweep, which neither product entry (POST
/// /api/v1/import-repo/remove, FU-20; `mega2 import-repo remove`, FU-21) can
/// do. Not a supported API.
#[doc(hidden)]
pub mod import_repo_ops {
    pub use crate::ceres::pack::import_repo::detach_for_integration_test;
}

/// Production admission primitives for integration fixtures.
#[doc(hidden)]
pub mod snowflake_ops {
    pub use crate::{
        context::admit_existing_database,
        jupiter::redis::{snowflake_db_id, snowflake_worker::close_process_worker},
    };
}

/// Internal seam so schema integration tests can run the real migration
/// runner. Not a product CLI or API.
#[doc(hidden)]
pub mod traces_migration_ops {
    pub use crate::jupiter::migration::apply_migrations;
}

/// Internal seam for IT bridging promote (UN-35) until `authz-audit promote`
/// lands in UN-37. Not a supported API.
#[doc(hidden)]
pub mod authz_audit_ops {
    pub use crate::contract::policy::{
        baseline_promotion::{PromoteFence, PromoteRequest, content_digest, promote},
        secure_artifact::RestrictedRoot,
    };
}

/// Internal assembly seam for the opt-in history projection benchmark (HP-24).
/// Not a supported API.
#[doc(hidden)]
pub mod view_bench_ops {
    use std::{path::Path, sync::Arc};

    use git_internal::{
        hash::ObjectHash,
        internal::object::{commit::Commit, tree::Tree},
    };
    use sea_orm::{DatabaseConnection, DatabaseTransaction};

    use crate::{
        MegaError,
        config::{Config, DbConfig, testing::isolated_config},
        jupiter::{
            service::{
                view_metrics::ViewMetrics,
                view_projection_service::{CatchUpOutcome, ViewProjectionService},
            },
            storage::{Storage, object_storage::mock_object_storage},
        },
    };
    pub use crate::{
        ceres::view::filter::{
            CanonicalFilter, Filter, parse_for_registration,
            validate::{
                REGISTER_SCALE_LIMITS, RegistrationCheck, ScaleLimits, validate_for_registration,
            },
        },
        common::utils::generate_id,
        jupiter::{
            storage::{
                init::database_connection, view_root_chain::RootChainOutcome,
                view_storage::ViewLockMode,
            },
            utils::converter::sort_git_tree_items,
        },
    };

    pub struct BenchHarness {
        storage: Storage,
        projection: ViewProjectionService,
    }

    impl BenchHarness {
        pub async fn new(
            connection: Arc<DatabaseConnection>,
            batch_size: usize,
            base_dir: &Path,
        ) -> Result<Self, MegaError> {
            let mut config = isolated_config(base_dir);
            config.views.batch_size = u64::try_from(batch_size)
                .map_err(|_| MegaError::Other("benchmark batch size is too large".into()))?;
            let storage =
                Storage::new_with_connection(Arc::new(config), connection, mock_object_storage())
                    .await?;
            let projection = ViewProjectionService::new(storage.clone(), ViewMetrics::default());
            Ok(Self {
                storage,
                projection,
            })
        }

        pub fn config(&self) -> Arc<Config> {
            self.storage.config()
        }

        pub async fn extend_root_chain(
            &self,
            batch_size: usize,
        ) -> Result<RootChainOutcome, MegaError> {
            self.storage
                .view_storage()
                .extend_root_chain(None, batch_size, ViewLockMode::Try)
                .await
        }

        pub async fn catch_up(&self, filter_pk: i64) -> Result<bool, MegaError> {
            Ok(matches!(
                self.projection.catch_up(filter_pk).await?,
                CatchUpOutcome::Ready
            ))
        }

        pub async fn save_commits(&self, commits: Vec<Commit>) -> Result<(), MegaError> {
            self.storage
                .mono_storage()
                .save_mega_commits(commits, None)
                .await
        }

        pub async fn save_trees(
            &self,
            trees: Vec<Tree>,
            commit_id: ObjectHash,
        ) -> Result<(), MegaError> {
            self.storage
                .mono_storage()
                .save_mega_trees(trees, commit_id, None)
                .await
        }

        pub async fn insert_root_ref(
            &self,
            transaction: &DatabaseTransaction,
            model: crate::mega_refs::Model,
        ) -> Result<(), MegaError> {
            self.storage
                .mono_storage()
                .insert_ref_if_not_exists_in_txn(transaction, model)
                .await?;
            Ok(())
        }

        pub async fn cas_root_ref(
            &self,
            transaction: &DatabaseTransaction,
            expected_commit: &str,
            expected_tree: &str,
            next_commit: &str,
            next_tree: &str,
        ) -> Result<bool, MegaError> {
            self.storage
                .mono_storage()
                .cas_update_root_main_ref_in_txn(
                    transaction,
                    Some(expected_commit),
                    Some(expected_tree),
                    next_commit,
                    next_tree,
                )
                .await
        }
    }

    pub fn db_config(db_url: String) -> DbConfig {
        DbConfig {
            db_url,
            ..DbConfig::default()
        }
    }
}

// Public entry points for the thin `mega2` binary (composition root).
pub use cli::parse;
pub use common::errors::MegaError;

/// Internal seam for github_sync loopback ITs (plan-20260916 GS-07).
#[doc(hidden)]
pub mod github_sync {
    pub use crate::{
        api::router::github_sync::{
            AbortCommitResult, CommittedAbortTransition, CommittedOperatorPushTransition,
            OperatorExpectedTipsRequest, OperatorForceOrResetOutcome, RevalidatedOperatorTips,
            TracingOperatorAuditSink, ValidatedExpectedTipsPreflight,
            classify_operator_abort_event_eligibility,
            classify_operator_force_or_reset_event_eligibility,
            emit_committed_operator_abort_event, emit_committed_operator_force_event,
            execute_operator_abort, execute_operator_cursor_reset, execute_operator_force,
            execute_operator_force_with_hooks, preflight_operator_expected_tips,
            revalidate_operator_expected_tips, verify_preflight_generation_unchanged,
        },
        ceres::{
            github_sync::{
                key::{GithubSyncKey, held},
                pack_bridge::{
                    PACK_BRIDGE_CAPACITY, PACK_BRIDGE_MAX_CHUNK_BYTES, PackBridge,
                    PackBridgeControl, PackBridgeTerminal,
                },
                poller::{
                    AdvertisedOid, CommittedPollTransition, DEFAULT_POLLER_SHUTDOWN_TIMEOUT,
                    DivergedWithIntent, DivergedWithoutIntent, GithubSyncPollerService,
                    PollAdvertiseError, PollAdvertiser, PollBindingIdentity, PollClassification,
                    PollClassifier, PollClock, PollInFlightSnapshot, PollOnceError,
                    PollOnceVerdict, PollParkCursorWriter, PollParkOutcome,
                    PollParkWithoutIntentCursorWriter, PollRecoverIdleOutcome,
                    PollRetryPromoteOutcome, PollRoundDispatchOutcome, PollRoundError,
                    PollSelfCompleteOutcome, PollSnapshot, PollTickSelector, Q4PollClassifier,
                    RetryCandidate, SshPollAdvertiser, TokioPollClock,
                    apply_poll_park_diverged_with_intent, apply_poll_park_diverged_without_intent,
                    apply_poll_parked_intent_retry, apply_poll_recover_parked_to_idle,
                    apply_poll_self_complete, classify_parked_intent_retry,
                    classify_parked_intent_retry_from_result, classify_poll_snapshot,
                    dispatch_poll_verdict, emit_committed_poll_transition, poll_once_classify,
                    poll_snapshot_from_cursor, run_poll_round,
                },
                send_pack::{
                    Advertisement, ForceReportFailureKind, ForceReportOutcome, PACK_WRITE_WINDOW,
                    ReceivePack, ReceivePackBridgeError, ReceivePackDeadlines, WriteStats,
                    advertise, begin, begin_with_deadlines, build_command_frame,
                    classify_force_report_bytes, classify_force_report_result,
                },
                ssh::{SshError, SshSession, SshStage, connect},
                worker::{
                    DEFAULT_WORKER_POLL_INTERVAL, DEFAULT_WORKER_SHUTDOWN_TIMEOUT,
                    ForceConvergenceInput, ForceConvergenceOutcome, ForceExecutionResult,
                    GithubSyncWorker, ValidatedForce, WorkerAttemptOutcome,
                    converge_force_report_outcome, emit_committed_policy_abort_event,
                    emit_committed_pushed_event, send_reported_pack, send_reported_stream,
                },
            },
            pack::{PackStreamError, ReportedPackStream},
        },
        context::AppContext,
        jupiter::{
            service::{
                storage_event::GithubSyncStateTransition,
                storage_event_emitter::{
                    AdmissionDisposition, StorageEventEmitter, github_sync_event_id,
                },
                storage_event_transport::{
                    EventTarget, EventTransport, TransportError, TransportSuccess,
                },
            },
            storage::github_sync_cursor::{
                CursorCasPrecondition, CursorStorageError, GithubSyncCursorStorage,
                PrepareIntentRequest, SyncIntentKey,
            },
        },
        server::{
            CommonHttpOptions,
            http_server::{spawn_github_sync_poller_task, start_http},
        },
    };

    /// Construct a [`ReportedPackStream`] for integration tests (`OX-72`).
    pub fn reported_pack_stream_for_it(
        rx: tokio::sync::mpsc::Receiver<Result<bytes::Bytes, PackStreamError>>,
        cancel: tokio_util::sync::CancellationToken,
        coordinator: Option<tokio::task::JoinHandle<()>>,
    ) -> ReportedPackStream {
        ReportedPackStream::new(rx, cancel, coordinator)
    }

    pub fn install_openssh(openssh: &str) -> Result<GithubSyncKey, crate::MegaError> {
        crate::ceres::github_sync::key::install_openssh_for_it(openssh)
    }

    pub fn clear_held() {
        crate::ceres::github_sync::key::clear_held_for_it();
    }

    /// Internal seam for B3 transactional github_sync ITs (`OX-10`, `OX-183`, `OX-35`).
    pub mod b3_it {
        pub use crate::{
            callisto::{
                github_sync_outbox::{
                    BindingIdentitySnapshot, Entity as GithubSyncOutboxEntity, OutboxEventKind,
                    OutboxRowCandidate, compute_binding_config_identity,
                },
                sea_orm_active_enums::PushQueueKindEnum,
            },
            ceres::api_service::cache::GitObjectCache,
            common::utils::MEGA_BRANCH_NAME,
            contract::vault::integration::vault_core::VaultCore,
            jupiter::{
                migration::apply_migrations,
                service::push_queue_service::{
                    EnqueueRequest, ExecuteOutcome, ExecuteRequest, FrozenGithubSyncBindings,
                    GithubSyncB3Observer, GithubSyncBindingSnapshot, PushExecContext, PushPayload,
                    push_operation_id,
                },
                storage::{
                    Storage,
                    base_storage::StorageConnector,
                    github_sync_outbox::GithubSyncOutboxStorage,
                    object_storage::mock_object_storage,
                    push_queue_storage::{ClaimOutcome, EnqueueOutcome},
                },
            },
        };
    }
}

/// Hidden re-exports for the `migrate_local_to_s3` auxiliary binary (ORB-06).
#[doc(hidden)]
pub mod orbit_bin_api {
    pub use crate::orbit::{
        error::{IoOrbitError, OrbitResult},
        factory::{ObjectStorageBackend, ObjectStorageConfig},
        head_result_to_exists,
    };
}

#[cfg(mega2_test_seam)]
#[doc(hidden)]
pub mod traces_typed_test_ops {
    use std::time::Instant;

    use sea_orm::DatabaseConnection;

    pub use crate::jupiter::{
        service::trace_typed_migration_service::{
            ActivateReport, ImportReport, ImportStop, KeysetPrepareReport, ReadyReport,
            RecoveryRecord, VerifyReport,
        },
        storage::{
            trace_storage_state_storage::TypedWriteMode,
            trace_typed_storage::{ImportCapacityLimits, ImportPageStop},
        },
    };
    use crate::orbit_api::factory::MegaObjectStorageWrapper;

    pub struct BeginReport {
        pub maintenance_id: String,
        pub state: &'static str,
        pub journal_watermark: [u8; 32],
        pub journal_count: i64,
        pub visible_watermark: [u8; 32],
        pub visible_count: i64,
    }

    pub async fn prepare_indexes(
        db: &DatabaseConnection,
    ) -> Result<KeysetPrepareReport, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::prepare_keyset_indexes(db).await
    }

    pub async fn begin(
        db: &DatabaseConnection,
        maintenance_id: &str,
    ) -> Result<BeginReport, crate::MegaError> {
        let report =
            crate::jupiter::service::trace_typed_migration_service::begin_typed_maintenance(
                db,
                maintenance_id,
            )
            .await?;
        Ok(BeginReport {
            maintenance_id: report.maintenance_id,
            state: report.state,
            journal_watermark: report.journal_watermark,
            journal_count: report.journal_count,
            visible_watermark: report.visible_watermark,
            visible_count: report.visible_count,
        })
    }

    pub async fn import(
        db: &DatabaseConnection,
        store: &MegaObjectStorageWrapper,
        limits: &ImportCapacityLimits,
        deadline: Instant,
    ) -> Result<ImportReport, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::import_visible_history(
            db, store, limits, deadline,
        )
        .await
    }

    pub async fn verify(
        db: &DatabaseConnection,
        store: &MegaObjectStorageWrapper,
        read_only: bool,
        deadline: Instant,
    ) -> Result<VerifyReport, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::verify_visible_history(
            db, store, read_only, deadline,
        )
        .await
    }

    pub async fn ready(
        db: &DatabaseConnection,
        store: &MegaObjectStorageWrapper,
        deadline: Instant,
    ) -> Result<ReadyReport, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::ready_typed_history(
            db, store, deadline,
        )
        .await
    }

    pub async fn record_recovery(
        db: &DatabaseConnection,
        maintenance_id: &str,
        evidence: &[u8],
        source_digest: &[u8; 32],
        db_backup_digest: &[u8; 32],
        object_backup_digest: &[u8; 32],
    ) -> Result<RecoveryRecord, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::record_typed_recovery(
            db,
            crate::jupiter::service::trace_typed_migration_service::RecoveryInput {
                maintenance_id,
                evidence,
                source_digest,
                db_backup_digest,
                object_backup_digest,
            },
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn admission_set_for_test(
        db: &DatabaseConnection,
        reserved_byte_limit: i64,
        archive_gate: &str,
        archive_delay_seconds: Option<i64>,
        data_free_bytes: i64,
        wal_free_bytes: i64,
        data_probe_id: &str,
        wal_probe_id: &str,
        probe_fresh_seconds: i64,
        instance_limit: i64,
        wal_coefficient: i64,
        external_wal_bytes: i64,
        data_coefficient: i64,
        external_data_bytes: i64,
    ) -> Result<(), crate::MegaError> {
        if reserved_byte_limit < 0 {
            return Err(crate::MegaError::Other(
                "reserved byte limit must be >= 0".to_owned(),
            ));
        }
        if archive_gate == "open" && archive_delay_seconds.is_none_or(|value| value <= 0) {
            return Err(crate::MegaError::Other(
                "open archive gate requires a positive delay".to_owned(),
            ));
        }
        if data_free_bytes < 0
            || wal_free_bytes < 0
            || probe_fresh_seconds <= 0
            || instance_limit < 1
            || wal_coefficient < 1
            || external_wal_bytes < 0
            || data_coefficient < 1
            || external_data_bytes < 0
        {
            return Err(crate::MegaError::Other(
                "admission values are outside their bounds".to_owned(),
            ));
        }
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, archive_delay_seconds,
                data_free_bytes, wal_free_bytes, data_probe_id, wal_probe_id,
                probe_fresh_seconds, instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes,
                data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 0, 0, 0, 0)
             ON CONFLICT (singleton) DO UPDATE SET
                reserved_byte_limit = EXCLUDED.reserved_byte_limit,
                archive_gate = EXCLUDED.archive_gate,
                archive_delay_seconds = EXCLUDED.archive_delay_seconds,
                data_free_bytes = EXCLUDED.data_free_bytes,
                wal_free_bytes = EXCLUDED.wal_free_bytes,
                data_probe_id = EXCLUDED.data_probe_id,
                wal_probe_id = EXCLUDED.wal_probe_id,
                probe_fresh_seconds = EXCLUDED.probe_fresh_seconds,
                instance_limit = EXCLUDED.instance_limit,
                wal_coefficient = EXCLUDED.wal_coefficient,
                external_wal_bytes = EXCLUDED.external_wal_bytes,
                data_coefficient = EXCLUDED.data_coefficient,
                external_data_bytes = EXCLUDED.external_data_bytes",
            [
                sea_orm::Value::from(reserved_byte_limit),
                sea_orm::Value::from(archive_gate.to_owned()),
                sea_orm::Value::from(archive_delay_seconds),
                sea_orm::Value::from(data_free_bytes),
                sea_orm::Value::from(wal_free_bytes),
                sea_orm::Value::from(data_probe_id.to_owned()),
                sea_orm::Value::from(wal_probe_id.to_owned()),
                sea_orm::Value::from(i32::try_from(probe_fresh_seconds).unwrap_or(i32::MAX)),
                sea_orm::Value::from(i32::try_from(instance_limit).unwrap_or(i32::MAX)),
                sea_orm::Value::from(i32::try_from(wal_coefficient).unwrap_or(i32::MAX)),
                sea_orm::Value::from(external_wal_bytes),
                sea_orm::Value::from(i32::try_from(data_coefficient).unwrap_or(i32::MAX)),
                sea_orm::Value::from(external_data_bytes),
            ],
        ))
        .await?;
        Ok(())
    }

    pub fn publisher_new_mode(store: &MegaObjectStorageWrapper) -> TypedWriteMode {
        crate::jupiter::service::trace_publish_service::TracePublishService::new(store.clone())
            .write_mode()
    }

    pub fn publisher_explicit_mode(
        store: &MegaObjectStorageWrapper,
        mode: TypedWriteMode,
    ) -> TypedWriteMode {
        crate::jupiter::service::trace_publish_service::TracePublishService::with_typed_write_mode(
            store.clone(),
            mode,
        )
        .write_mode()
    }

    pub fn publisher_production_mode(store: &MegaObjectStorageWrapper) -> TypedWriteMode {
        crate::jupiter::service::trace_publish_service::TracePublishService::production(
            store.clone(),
        )
        .write_mode()
    }

    pub async fn journal_visible_after_unknown(
        db: &DatabaseConnection,
        stream_id: &str,
        idempotency_key: &str,
        new_tip: &str,
    ) -> Result<bool, crate::MegaError> {
        crate::jupiter::storage::trace_stream_storage::journal_visible_after_unknown(
            db,
            stream_id,
            idempotency_key,
            new_tip,
        )
        .await
    }

    pub async fn index_once_for_test(
        db: &DatabaseConnection,
        store: &MegaObjectStorageWrapper,
        typed: bool,
    ) -> Result<usize, crate::MegaError> {
        let mode = if typed {
            TypedWriteMode::TypedV2
        } else {
            TypedWriteMode::LegacyOnly
        };
        crate::jupiter::service::trace_index_worker::TraceIndexWorker::production(
            db.clone(),
            store.clone(),
            mode,
        )
        .index_once()
        .await
    }

    pub async fn activate_for_test(
        db: &DatabaseConnection,
    ) -> Result<ActivateReport, crate::MegaError> {
        crate::jupiter::service::trace_typed_migration_service::commit_activation(db).await
    }

    pub fn mock_objects() -> MegaObjectStorageWrapper {
        crate::jupiter::storage::object_storage::mock_object_storage()
    }

    pub fn historical_oid(
        hash_kind: &str,
        object_type: &str,
        payload: &[u8],
    ) -> Result<String, crate::MegaError> {
        crate::jupiter::storage::trace_object_storage::git_object_oid(
            hash_kind,
            object_type,
            payload,
        )
    }

    pub async fn put_historical(
        store: &MegaObjectStorageWrapper,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        bytes: &[u8],
    ) -> Result<(), crate::MegaError> {
        crate::jupiter::storage::trace_object_storage::put_raw(
            store, stream_id, hash_kind, oid, bytes,
        )
        .await
    }
}
