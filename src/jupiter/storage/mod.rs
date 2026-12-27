pub mod artifact_storage;
pub mod audit_storage;
pub mod base_storage;
pub mod blob_path_index;
pub mod buck_storage;
pub mod cl_storage;
pub mod commit_binding_storage;
pub mod composite_namespace;
pub mod conversation_storage;
pub(crate) mod fixed_projection;
pub mod git_db_storage;
pub mod github_sync_cursor;
pub mod github_sync_outbox;
pub mod gpg_storage;
#[cfg(test)]
pub(crate) mod group_storage;
pub mod init;
pub mod issue_storage;
pub mod lfs_db_storage;
pub mod media_paging_storage;
pub mod mono_storage;
pub(crate) mod mst2_build_views;
pub mod mst2_git_retention;
pub(crate) mod mst2_publication_storage;
pub mod mst2_retention;
pub mod mst2_retention_maintenance;
pub mod mst2_retention_store;
pub(crate) mod native_chunk_map;
pub mod native_metadata_install;
pub(crate) mod native_publication_storage;
pub(crate) mod native_snapshot_session;
pub mod notification_storage;
pub mod object_storage;
pub mod oci_db_storage;
pub mod push_queue_storage;
pub(crate) mod qualified_metadata_family;
pub mod stg_common;
pub mod storage_locator;
pub(crate) mod trace_credential_storage;
pub mod trace_fragment_storage;
pub mod trace_object_storage;
pub mod trace_projection_storage;
pub mod trace_search_index_storage;
pub mod trace_search_storage;
pub(crate) mod trace_snapshot_storage;
pub mod trace_storage_state_storage;
pub mod trace_stream_storage;
pub mod trace_target_storage;
pub mod trace_typed_admission_storage;
pub mod trace_typed_reservation_storage;
pub mod trace_typed_storage;
pub mod user_storage;
pub mod vault_storage;
pub mod view_admission;
#[cfg(test)]
mod view_ops_tests;
pub mod view_projection_storage;
pub mod view_root_chain;
pub mod view_storage;
#[cfg(test)]
pub(crate) mod view_test_fixtures;
pub mod view_tree_source;
pub mod webhook_storage;

use std::sync::Arc;

use git_internal::{
    hash::ObjectHash,
    internal::object::{ObjectTrait, tree::Tree},
};
use sea_orm::{ColumnTrait, Condition, DatabaseConnection, EntityTrait, QueryFilter};
use tokio::sync::Semaphore;

#[cfg(test)]
use crate::jupiter::storage::group_storage::GroupStorage;
use crate::{
    callisto::mega_refs,
    ceres::view::VIEW_URL_RESERVED_NAMES,
    common::errors::MegaError,
    config::{Config, PushPolicy, reload::ConfigHandle, validate::validate_buck_config},
    contract::{policy::entitystore::SharedEntityStore, vault::integration::vault_core::VaultCore},
    jupiter::{
        service::{
            artifact_service::ArtifactService,
            buck_service::BuckService,
            cl_service::CLService,
            git_service::GitService,
            import_service::ImportService,
            lfs_service::LfsService,
            mono_service::MonoService,
            oci_service::OciService,
            push_queue_service::PushQueueService,
            view_metrics::ViewMetrics,
            view_projection_service::ViewProjectionService,
            view_worker::{ViewRuntime, ViewSignal},
            webhook_service::WebhookService,
        },
        storage::{
            audit_storage::AuditStorage,
            base_storage::{BaseStorage, StorageConnector},
            buck_storage::BuckStorage,
            cl_storage::ClStorage,
            commit_binding_storage::CommitBindingStorage,
            conversation_storage::ConversationStorage,
            git_db_storage::GitDbStorage,
            gpg_storage::GpgStorage,
            init::database_connection,
            issue_storage::IssueStorage,
            lfs_db_storage::LfsDbStorage,
            media_paging_storage::MediaPagingStorage,
            mono_storage::MonoStorage,
            notification_storage::NotificationStorage,
            object_storage::MegaObjectStorageWrapper,
            oci_db_storage::OciDbStorage,
            push_queue_storage::PushQueueStorage,
            user_storage::UserStorage,
            vault_storage::VaultStorage,
            view_storage::ViewStorage,
            webhook_storage::WebhookStorage,
        },
    },
};

#[derive(Clone)]
pub struct AppService {
    pub mono_storage: MonoStorage,
    pub git_db_storage: GitDbStorage,
    pub gpg_storage: GpgStorage,
    pub lfs_db_storage: LfsDbStorage,
    pub user_storage: UserStorage,
    #[cfg(test)]
    pub(crate) group_storage: GroupStorage,
    pub vault_storage: VaultStorage,
    pub view_storage: ViewStorage,
    pub cl_storage: ClStorage,
    pub issue_storage: IssueStorage,
    pub conversation_storage: ConversationStorage,
    pub commit_binding_storage: CommitBindingStorage,
    pub push_queue_storage: PushQueueStorage,
    pub buck_storage: BuckStorage,
    pub webhook_storage: WebhookStorage,
    pub audit_storage: AuditStorage,
    pub oci_db_storage: OciDbStorage,
    pub media_paging_storage: MediaPagingStorage,
}

impl AppService {
    fn mock() -> Arc<Self> {
        let mock = BaseStorage::mock();
        // For tests and in-memory workflows we don't need a real persistent
        // object storage. Use a filesystem-backed storage rooted in the system
        // temp directory to provide a lightweight implementation.
        Arc::new(Self {
            mono_storage: MonoStorage { base: mock.clone() },
            git_db_storage: GitDbStorage { base: mock.clone() },
            gpg_storage: GpgStorage { base: mock.clone() },
            lfs_db_storage: LfsDbStorage { base: mock.clone() },
            user_storage: UserStorage { base: mock.clone() },
            #[cfg(test)]
            group_storage: GroupStorage { base: mock.clone() },
            vault_storage: VaultStorage { base: mock.clone() },
            view_storage: ViewStorage::new(mock.clone()),
            cl_storage: ClStorage { base: mock.clone() },
            issue_storage: IssueStorage { base: mock.clone() },
            conversation_storage: ConversationStorage { base: mock.clone() },
            commit_binding_storage: CommitBindingStorage { base: mock.clone() },
            push_queue_storage: PushQueueStorage::new(mock.clone()),
            buck_storage: BuckStorage { base: mock.clone() },
            webhook_storage: WebhookStorage { base: mock.clone() },
            audit_storage: AuditStorage { base: mock.clone() },
            oci_db_storage: OciDbStorage { base: mock.clone() },
            media_paging_storage: MediaPagingStorage::new(mock.clone()),
        })
    }
}

#[derive(Clone)]
pub struct Storage {
    pub(crate) app_service: Arc<AppService>,
    /// Derived native projection memoization, scoped to this storage assembly.
    /// Clones share it; independent databases/backends never share entries.
    pub(crate) frame_cache: Arc<crate::ceres::snapshot::frame_cache::FrameCache>,
    pub(crate) native_projection_cache: Arc<crate::ceres::snapshot::pages::NativeProjectionCache>,
    /// Only chunk-map receipts use this backend. Never use it for Git bytes.
    pub(crate) local_build_receipts: Option<MegaObjectStorageWrapper>,
    pub(crate) native_chunk_maps:
        Arc<tokio::sync::OnceCell<native_chunk_map::PostgresChunkMapRepository>>,
    /// Maintenance bound for the repository `chunk_maps()` builds on first
    /// use. A repository set into `native_chunk_maps` keeps its own bound.
    #[cfg(test)]
    pub(crate) test_chunk_map_maintenance_bound: Option<std::time::Duration>,
    pub(crate) native_snapshot_sessions:
        Arc<tokio::sync::OnceCell<native_snapshot_session::PostgresNativeSessionRepository>>,
    #[cfg(test)]
    pub(crate) shadow_qualified_metadata:
        Arc<tokio::sync::OnceCell<qualified_metadata_family::ShadowQualifiedMetadataWriter>>,
    pub(crate) rooted_qualified_metadata: Arc<
        tokio::sync::OnceCell<Arc<qualified_metadata_family::RootedQualifiedMetadataRepository>>,
    >,
    pub(crate) projection_observation_sink:
        Option<Arc<crate::ceres::snapshot::projection_writer::ProjectionObservationSink>>,
    /// The Git/MST2 retention boundary (spec 10 §7). Wired for PostgreSQL;
    /// without it `mst2.reclamation_mode = "derived_and_shared_git"` refuses
    /// to start.
    pub(crate) git_retention_port:
        Option<Arc<dyn crate::ceres::snapshot::git_retention::GitRetentionPort>>,
    pub cl_service: CLService,
    pub push_queue_service: PushQueueService,
    pub artifact_service: ArtifactService,
    pub buck_service: BuckService,
    pub mono_service: MonoService,
    pub import_service: ImportService,
    pub git_service: GitService,
    pub lfs_service: LfsService,
    pub oci_service: OciService,
    pub config_handle: ConfigHandle,
    pub config: Arc<Config>,
    pub webhook_service: WebhookService,
    pub storage_event_emitter: crate::jupiter::service::storage_event_emitter::StorageEventEmitter,
    pub notification_storage: notification_storage::NotificationStorage,
    pub(crate) view_runtime: Arc<ViewRuntime>,
    /// Per-process GIN readiness shared with the background builder.
    pub(crate) trace_search_index_service:
        crate::jupiter::service::trace_search_index_service::TraceSearchIndexService,
    /// Shared authorization snapshot holder (ADR-UN-02). Injected by
    /// `AppContext`; the same `Arc` is shared with the HTTP state so the write
    /// path (notify) and read path (guard/push) observe the same instance.
    pub(crate) entity_store: Arc<SharedEntityStore>,
    /// Server-side commit-signing vault handle (MC-09). `None` in tests and
    /// other non-production assemblies; the synthetic-commit sites fail
    /// closed when it is absent. Injected by `AppContext::new` via
    /// [`Storage::with_vault`].
    pub(crate) vault: Option<VaultCore>,
}

impl Storage {
    pub(crate) async fn rooted_qualified_metadata_writer(
        &self,
    ) -> Result<&qualified_metadata_family::RootedQualifiedMetadataRepository, MegaError> {
        self.rooted_qualified_metadata
            .get_or_try_init(|| async {
                let repository = Arc::new(
                    qualified_metadata_family::RootedQualifiedMetadataRepository::open(
                        self.mono_storage().get_connection(),
                        &self.config().database,
                    )
                    .await?,
                );
                repository
                    .maintenance_tick(64)
                    .await
                    .map_err(|error| MegaError::Other(error.to_string()))?;
                // FIX-OX-26: the perpetual maintenance background loop contends with
                // heavy test fixtures for the DB pool (observed 10-18s `pool::acquire`
                // starvation during `bounded_objects` 32-object setup), stalling the
                // fail-closed full-suite gates. One `maintenance_tick` at init (above)
                // is sufficient for correctness; skipping the background loop during
                // tests keeps heavy fixtures deterministic. AC-4: no assertion or
                // product-observable-behavior change, no hidden serialization.
                #[cfg(not(test))]
                qualified_metadata_family::RootedQualifiedMetadataRepository::start_maintenance(
                    &repository,
                );
                Ok::<_, MegaError>(repository)
            })
            .await
            .map(Arc::as_ref)
    }

    #[cfg(test)]
    pub(crate) async fn shadow_qualified_metadata_writer(
        &self,
    ) -> Result<&qualified_metadata_family::ShadowQualifiedMetadataWriter, MegaError> {
        self.shadow_qualified_metadata
            .get_or_try_init(|| async {
                qualified_metadata_family::ShadowQualifiedMetadataWriter::open(
                    self.mono_storage().get_connection(),
                    &self.config().database,
                )
                .await
            })
            .await
    }

    pub async fn new(
        config: Arc<Config>,
        object_store: MegaObjectStorageWrapper,
    ) -> Result<Self, MegaError> {
        let connection = Arc::new(database_connection(&config.database).await?);
        Self::new_with_connection(config, connection, object_store).await
    }

    /// Build storage over an existing DB connection. Used by `AppContext::new`,
    /// which builds the connection once and shares it with the DB-only vault
    /// bootstrap, so object-storage credentials supplied as vault `SecretRef`s
    /// can be resolved before the object store is constructed (config.md stage 6
    /// / vault.md stage G).
    pub async fn new_with_connection(
        config: Arc<Config>,
        connection: Arc<DatabaseConnection>,
        object_store: MegaObjectStorageWrapper,
    ) -> Result<Self, MegaError> {
        let config_handle = ConfigHandle::from_arc(config.clone());
        let notification_storage = NotificationStorage::new(connection.clone());
        let base = BaseStorage::new(connection.clone()).with_mst2_publication(
            config.mst2.publication_enabled,
            config.mst2.writer_epoch_i64(),
        );
        let view_runtime = Arc::new(ViewRuntime::new());

        let mono_storage = MonoStorage { base: base.clone() };
        let git_db_storage = GitDbStorage { base: base.clone() };
        let gpg_storage = GpgStorage { base: base.clone() };
        let lfs_db_storage = LfsDbStorage { base: base.clone() };
        let user_storage = UserStorage { base: base.clone() };
        #[cfg(test)]
        let group_storage = GroupStorage { base: base.clone() };
        let cl_storage = ClStorage { base: base.clone() };
        let issue_storage = IssueStorage { base: base.clone() };
        let vault_storage = VaultStorage { base: base.clone() };
        let conversation_storage = ConversationStorage { base: base.clone() };
        // `object_store` is injected by the caller (built via `build_object_storage`),
        // which delegates to the inlined orbit factory.
        let lfs_service = LfsService {
            lfs_storage: lfs_db_storage.clone(),
            obj_storage: object_store.clone(),
            // Disabled until `bind_storage_event_emitter` enables it, but it
            // already carries the configured `installation_id` (WH-15).
            storage_event_emitter:
                crate::jupiter::service::storage_event_emitter::StorageEventEmitter::from_config_disabled(&config),
        };

        let commit_binding_storage = CommitBindingStorage { base: base.clone() };
        let push_queue_storage = PushQueueStorage::new(base.clone())
            .with_native_publication(config.mst2.publication_enabled);
        let buck_storage = BuckStorage { base: base.clone() };

        let webhook_storage = WebhookStorage { base: base.clone() };
        let audit_storage = AuditStorage { base: base.clone() };
        let oci_db_storage = OciDbStorage { base: base.clone() };
        let media_paging_storage = MediaPagingStorage::new(base.clone());
        let oci_service = OciService {
            oci_storage: oci_db_storage.clone(),
            obj_storage: object_store.clone(),
        };
        let git_service = GitService {
            obj_storage: object_store.clone(),
        };
        let mono_service = MonoService {
            mono_storage: mono_storage.clone(),
            git_service: git_service.clone(),
        };

        let import_service = ImportService {
            git_db_storage: git_db_storage.clone(),
            git_service: git_service.clone(),
        };

        let buck_config = config.buck.clone().unwrap_or_default();

        validate_buck_config(&buck_config)?;

        let upload_semaphore = Arc::new(Semaphore::new(
            buck_config.upload_concurrency_limit as usize,
        ));
        let large_file_semaphore = Arc::new(Semaphore::new(
            buck_config.large_file_concurrency_limit as usize,
        ));

        let app_service = AppService {
            mono_storage: mono_storage.clone(),
            git_db_storage,
            gpg_storage,
            lfs_db_storage,
            user_storage,
            #[cfg(test)]
            group_storage,
            vault_storage,
            view_storage: ViewStorage::new(base.clone()),
            cl_storage: cl_storage.clone(),
            issue_storage,
            conversation_storage,
            commit_binding_storage,
            push_queue_storage: push_queue_storage.clone(),
            buck_storage,
            webhook_storage: webhook_storage.clone(),
            audit_storage,
            oci_db_storage,
            media_paging_storage,
        };
        let push_queue_service =
            PushQueueService::new(base.clone(), config.monorepo.push_policy.clone())
                .with_blob_path_hash_kind(config.monorepo.object_format.hash_kind()?)
                .with_view_signal(view_runtime.signal())
                .with_max_push_commits(config.monorepo.max_push_commits)
                .with_native_publication(config.mst2.publication_enabled);
        let artifact_service = ArtifactService::new(base.clone(), object_store.clone());
        let buck_service = BuckService::new(
            base.clone(),
            CLService::new(base.clone()),
            upload_semaphore,
            large_file_semaphore,
            buck_config,
            git_service.clone(),
        )?;

        let webhook_service =
            WebhookService::new(webhook_storage.clone(), config.webhook_delivery.clone())?;
        // Same disabled-with-installation-id emitter as the two services
        // above; `bind_storage_event_emitter` swaps in the enabled one.
        let storage_event_emitter =
            crate::jupiter::service::storage_event_emitter::StorageEventEmitter::from_config_disabled(&config);

        let storage = Storage {
            local_build_receipts: native_chunk_map::local_build_receipts(&config).await?,
            app_service: app_service.into(),
            frame_cache: Arc::new(crate::ceres::snapshot::frame_cache::FrameCache::new(
                &config.mst2,
            )),
            native_projection_cache: Arc::default(),
            native_snapshot_sessions: Arc::default(),
            native_chunk_maps: Arc::default(),
            #[cfg(test)]
            test_chunk_map_maintenance_bound: None,
            #[cfg(test)]
            shadow_qualified_metadata: Arc::default(),
            rooted_qualified_metadata: Arc::default(),
            projection_observation_sink: None,
            git_retention_port: (config.database.db_type == "postgres").then(|| {
                Arc::new(mst2_git_retention::PostgresGitRetentionPort::new(
                    connection.as_ref().clone(),
                ))
                    as Arc<dyn crate::ceres::snapshot::git_retention::GitRetentionPort>
            }),
            config_handle,
            config,
            cl_service: CLService::new(base.clone()),
            push_queue_service,
            artifact_service,
            buck_service,
            git_service,
            mono_service,
            import_service,
            lfs_service,
            oci_service,
            webhook_service,
            storage_event_emitter,
            notification_storage,
            view_runtime,
            trace_search_index_service:
                crate::jupiter::service::trace_search_index_service::TraceSearchIndexService::new(
                    connection.as_ref().clone(),
                ),
            entity_store: Arc::new(SharedEntityStore::default()),
            vault: None,
        };
        #[cfg(test)]
        if init::generic_history_bootstrap_active() {
            return Ok(storage);
        }
        storage.rooted_qualified_metadata_writer().await?;
        Ok(storage)
    }

    pub fn config_handle(&self) -> ConfigHandle {
        self.config_handle.clone()
    }

    /// Current process-local GIN readiness maintained by the background service.
    pub(crate) fn trace_search_index_state(
        &self,
    ) -> crate::jupiter::service::trace_search_index_service::IndexState {
        self.trace_search_index_service.state()
    }

    /// Shared authorization snapshot holder (ADR-UN-02). Returns the same `Arc`
    /// instance injected by `AppContext`.
    /// Replace the shared authorization snapshot holder. Test-only: production
    /// receives exactly one instance from `AppContext` (ADR-UN-02), and
    /// swapping it at runtime would break the object-identity guarantee the
    /// notify path depends on.
    #[cfg(test)]
    pub fn set_entity_store_for_test(&mut self, entity_store: Arc<SharedEntityStore>) {
        self.entity_store = entity_store;
    }

    pub fn entity_store(&self) -> Arc<SharedEntityStore> {
        self.entity_store.clone()
    }

    /// Inject the shared authorization snapshot holder (ADR-UN-02). Called once
    /// by `AppContext` during bootstrap; the same `Arc` is shared with the HTTP
    /// state.
    pub fn set_entity_store(&mut self, store: Arc<SharedEntityStore>) {
        self.entity_store = store;
    }

    /// Install the single application storage-event emitter owner (WH-11).
    /// Called once by `AppContext` during bootstrap after the target secrets
    /// have been resolved; the default constructed state is disabled.
    pub fn set_storage_event_emitter(
        &mut self,
        emitter: crate::jupiter::service::storage_event_emitter::StorageEventEmitter,
    ) {
        // LfsService is built before the vault-bound emitter exists (WH-11),
        // so rebinding must fan out (WH-05 / WH-07).
        self.lfs_service.storage_event_emitter = emitter.clone();
        self.storage_event_emitter = emitter;
    }

    /// The server-signing vault handle (MC-09), if wired in by `AppContext`.
    pub fn vault(&self) -> Option<&VaultCore> {
        self.vault.as_ref()
    }

    /// Builder-style injection of the server-signing vault handle (MC-09).
    /// Production calls this exactly once from `AppContext::new`; tests use
    /// it to inject a test `VaultCore`.
    pub fn with_vault(mut self, vault: VaultCore) -> Self {
        self.vault = Some(vault);
        self
    }

    pub fn config(&self) -> Arc<Config> {
        self.config_handle
            .snapshot()
            .unwrap_or_else(|_| Arc::clone(&self.config))
    }

    pub(crate) fn view_metrics(&self) -> ViewMetrics {
        self.view_runtime.metrics()
    }

    pub(crate) fn view_signal(&self) -> ViewSignal {
        self.view_runtime.signal()
    }

    pub(crate) fn view_projection_service(&self) -> ViewProjectionService {
        self.view_runtime
            .service_slot()
            .get_or_init(|| {
                let mut inner = self.clone();
                inner.view_runtime = Arc::new(self.view_runtime.without_service_slot());
                ViewProjectionService::new(inner, self.view_metrics())
            })
            .clone()
    }

    /// Refuse view-enabled startup when existing repository state occupies a
    /// URL namespace reserved for deterministic projections.
    pub async fn check_view_reserved_startup(&self) -> Result<(), MegaError> {
        let config = self.config();
        if !config.views.enabled {
            return Ok(());
        }

        let mono_storage = self.mono_storage();
        let mut conflicts = Vec::new();

        if let Some(root_ref) = mono_storage.get_main_ref("/").await? {
            let root_hash = ObjectHash::from_hex_for_kind(
                config.monorepo.object_hash_kind()?,
                &root_ref.ref_tree_hash,
            )
            .map_err(|_| {
                MegaError::Other(
                    "cannot validate View reserved names: root tree is unreadable".to_string(),
                )
            })?;
            let root_tree_model = mono_storage
                .get_tree_by_hash(&root_ref.ref_tree_hash)
                .await?
                .ok_or_else(|| {
                    MegaError::Other(
                        "cannot validate View reserved names: root tree is unreadable".to_string(),
                    )
                })?;
            let root_tree =
                Tree::from_bytes(&root_tree_model.sub_trees, root_hash).map_err(|_| {
                    MegaError::Other(
                        "cannot validate View reserved names: root tree is unreadable".to_string(),
                    )
                })?;
            for item in root_tree.tree_items {
                if VIEW_URL_RESERVED_NAMES.contains(&item.name.as_str()) {
                    conflicts.push(format!("root tree entry {:?}", item.name));
                }
            }
        }

        let reserved_prefixes = VIEW_URL_RESERVED_NAMES
            .into_iter()
            .flat_map(|name| [format!("/{name}"), name.to_string()]);
        let reserved_path_filter = reserved_prefixes.fold(Condition::any(), |condition, prefix| {
            condition.add(mega_refs::Column::Path.starts_with(prefix))
        });
        for reference in mega_refs::Entity::find()
            .filter(reserved_path_filter)
            .all(mono_storage.get_connection())
            .await?
        {
            if has_view_reserved_first_component(&reference.path) {
                conflicts.push(format!("mega_refs path {:?}", reference.path));
            }
        }

        if conflicts.is_empty() {
            return Ok(());
        }

        Err(MegaError::Other(format!(
            "[views] reserved-name conflict: {}. Resolve these conflicts manually; no supported removal path exists. Set [views] enabled = false and restart; see docs/configuration.md \"View reserved names\".",
            conflicts.join(", ")
        )))
    }

    /// TP-15 / 4.1 ②③⑥: DB-backed fail-closed checks at HTTP start.
    ///
    /// ①④⑤ live in [`Config::validate`] (no DB). ②③⑥ run here because they
    /// read `mega_cl`, `push_queue`, and `queue_control.last_policy`. Check ⑥
    /// (watermark reset) runs together with ③ only after a successful empty-queue
    /// policy switch.
    /// Refuse to start `derived_and_shared_git` without a wired port.
    pub fn check_mst2_reclamation_startup(&self) -> Result<(), MegaError> {
        crate::ceres::snapshot::git_retention::check_reclamation_startup(
            &self.config().mst2,
            self.git_retention_port.as_ref(),
        )
    }

    pub async fn prepare_push_policy_startup(&self) -> Result<(), MegaError> {
        let config = self.config();
        let policy = config.monorepo.push_policy.as_str();
        if config.monorepo.push_policy == PushPolicy::Trunk {
            let open = self.cl_storage().get_open_cls().await?;
            if !open.is_empty() {
                return Err(MegaError::Other(format!(
                    "push_policy=trunk refuses startup with {} open change list(s); close or merge them first",
                    open.len()
                )));
            }
        }

        let queue = self.push_queue_storage();
        if let Some((from, to)) = queue.switch_last_policy_if_queue_empty(policy).await? {
            tracing::info!(
                from = %from,
                to = %to,
                "push_policy morphology switch: blob_paths.indexed_push_id reset, last_policy updated"
            );
        }
        Ok(())
    }

    /// Get recommended concurrency limit for batch database operations.
    ///
    /// Calculates 50% of max_connection, bounded between 4 and max_connection.
    pub fn get_recommended_batch_concurrency(&self) -> usize {
        let max_conn = self.config().database.max_connection as usize;

        // Handle edge case where config might be 0 or invalid
        let safe_conn = if max_conn == 0 { 16 } else { max_conn };

        // Internal calculation using pure function
        calculate_db_concurrency_limit(safe_conn, 50, 4)
    }

    pub fn mono_storage(&self) -> MonoStorage {
        self.app_service.mono_storage.clone()
    }

    /// Begin a database transaction on the shared app connection (monorepo + import metadata).
    pub async fn begin_db_transaction(&self) -> Result<sea_orm::DatabaseTransaction, MegaError> {
        use sea_orm::TransactionTrait;
        self.mono_storage()
            .get_connection()
            .begin()
            .await
            .map_err(MegaError::Db)
    }

    /// Best-effort classification/logging helper for object storage "not found" errors
    /// when dealing with Git blobs.
    ///
    /// Behavior:
    /// - If `err` is not `MegaError::ObjStorageNotFound`, it is returned unchanged.
    /// - If it is `ObjStorageNotFound(msg)`, we:
    ///   - Look up blob metadata via `mega_blob` table
    ///   - Emit structured logs to distinguish:
    ///       - "missing_in_db_and_s3" (likely never written / invalid request)
    ///       - "missing_in_s3_but_has_meta" (data loss or external deletion)
    ///   - Return a new `MegaError::ObjStorageNotFound` whose message is prefixed with
    ///     a classification tag:
    ///       - "[obj_missing_in_db_and_s3] ..."
    ///       - "[obj_missing_in_s3_but_has_meta] ..."
    ///       - "[obj_meta_lookup_failed] ..." (if metadata lookup itself fails)
    pub async fn classify_blob_objstorage_not_found(
        &self,
        hash: &str,
        err: MegaError,
    ) -> MegaError {
        match err {
            MegaError::ObjStorageNotFound(_msg) => {
                let mono_storage = self.mono_storage();

                match mono_storage
                    .get_mega_blobs_by_hashes(vec![hash.to_string()])
                    .await
                {
                    Ok(blobs) if blobs.is_empty() => {
                        let friendly = format!(
                            "[obj_missing_in_db_and_s3] Blob {hash} not found in both object storage and metadata (likely never written or invalid request)"
                        );
                        tracing::warn!("{}", friendly);
                        MegaError::ObjStorageNotFound(friendly)
                    }
                    Ok(mut blobs) => {
                        let Some(blob) = blobs.pop() else {
                            let friendly = format!(
                                "[obj_missing_in_db_and_s3] Blob {hash} not found in both object storage and metadata (likely never written or invalid request)"
                            );
                            tracing::warn!("{}", friendly);
                            return MegaError::ObjStorageNotFound(friendly);
                        };
                        tracing::error!(
                            "[obj_missing_in_s3_but_has_meta] Object with hash {hash} missing in S3 but metadata exists in DB for blob_id {}; possible data loss or misconfiguration",
                            blob.blob_id,
                        );
                        MegaError::ObjStorageInconsistent(format!(
                            "[obj_missing_in_s3_but_has_meta] Object {hash} missing in S3 but metadata exists; possible data loss or misconfiguration"
                        ))
                    }
                    Err(_) => MegaError::ObjStorageInconsistent(format!(
                        "[obj_meta_lookup_failed] Failed to query blob {hash} metadata while handling ObjStorageNotFound"
                    )),
                }
            }
            other => other,
        }
    }

    pub fn git_db_storage(&self) -> GitDbStorage {
        self.app_service.git_db_storage.clone()
    }

    pub fn gpg_storage(&self) -> GpgStorage {
        self.app_service.gpg_storage.clone()
    }

    pub fn lfs_db_storage(&self) -> LfsDbStorage {
        self.app_service.lfs_db_storage.clone()
    }

    pub fn user_storage(&self) -> UserStorage {
        self.app_service.user_storage.clone()
    }

    #[cfg(test)]
    pub(crate) fn group_storage(&self) -> GroupStorage {
        self.app_service.group_storage.clone()
    }

    pub fn vault_storage(&self) -> VaultStorage {
        self.app_service.vault_storage.clone()
    }

    pub fn view_storage(&self) -> ViewStorage {
        self.app_service.view_storage.clone()
    }

    pub fn cl_storage(&self) -> ClStorage {
        self.app_service.cl_storage.clone()
    }

    pub fn issue_storage(&self) -> IssueStorage {
        self.app_service.issue_storage.clone()
    }

    pub fn conversation_storage(&self) -> ConversationStorage {
        self.app_service.conversation_storage.clone()
    }

    pub fn commit_binding_storage(&self) -> CommitBindingStorage {
        self.app_service.commit_binding_storage.clone()
    }

    pub fn push_queue_storage(&self) -> PushQueueStorage {
        self.app_service.push_queue_storage.clone()
    }

    pub fn buck_storage(&self) -> BuckStorage {
        self.app_service.buck_storage.clone()
    }

    pub fn webhook_storage(&self) -> WebhookStorage {
        self.app_service.webhook_storage.clone()
    }

    pub fn notification_storage(&self) -> notification_storage::NotificationStorage {
        self.notification_storage.clone()
    }

    pub fn audit_storage(&self) -> AuditStorage {
        self.app_service.audit_storage.clone()
    }

    pub fn oci_db_storage(&self) -> OciDbStorage {
        self.app_service.oci_db_storage.clone()
    }

    pub fn media_paging_storage(&self) -> MediaPagingStorage {
        self.app_service.media_paging_storage.clone()
    }

    #[cfg(test)]
    pub fn mock() -> Self {
        let mut config = crate::config::testing::isolated_config(
            std::env::temp_dir().join("mega2-storage-mock"),
        );
        config.database.max_connection = 16;
        config.database.min_connection = 8;
        let config = Arc::new(config);

        let app_service = AppService::mock();
        let webhook_service = WebhookService::mock(app_service.webhook_storage.clone());
        let view_runtime = Arc::new(ViewRuntime::new());

        Storage {
            local_build_receipts: None,
            app_service,
            frame_cache: Arc::new(crate::ceres::snapshot::frame_cache::FrameCache::new(
                &config.mst2,
            )),
            native_projection_cache: Arc::default(),
            native_snapshot_sessions: Arc::default(),
            native_chunk_maps: Arc::default(),
            #[cfg(test)]
            test_chunk_map_maintenance_bound: None,
            #[cfg(test)]
            shadow_qualified_metadata: Arc::default(),
            rooted_qualified_metadata: Arc::default(),
            projection_observation_sink: None,
            git_retention_port: None,
            // app_service: AppService::mock(),
            cl_service: CLService::mock(),
            push_queue_service: PushQueueService::new(
                BaseStorage::mock(),
                crate::config::PushPolicy::Review,
            )
            .with_view_signal(view_runtime.signal()),
            artifact_service: ArtifactService::mock(),
            buck_service: BuckService::mock(),
            config_handle: ConfigHandle::from_arc(config.clone()),
            config,
            git_service: GitService::mock(),
            mono_service: MonoService::mock(),
            import_service: ImportService::mock(),
            lfs_service: LfsService::mock(),
            oci_service: OciService::mock(),
            webhook_service,
            storage_event_emitter:
                crate::jupiter::service::storage_event_emitter::StorageEventEmitter::disabled(),
            notification_storage: NotificationStorage::new(Arc::new(DatabaseConnection::default())),
            view_runtime,
            trace_search_index_service:
                crate::jupiter::service::trace_search_index_service::TraceSearchIndexService::new(
                    DatabaseConnection::default(),
                ),
            entity_store: Arc::new(SharedEntityStore::default()),
            vault: None,
        }
    }
}

// Private helper function for concurrency calculation
// This is a pure function for easy testing and potential reuse
fn calculate_db_concurrency_limit(
    max_connections: usize,
    percentage: usize,
    min_limit: usize,
) -> usize {
    let calculated = (max_connections * percentage) / 100;
    calculated.max(min_limit).min(max_connections)
}

fn has_view_reserved_first_component(path: &str) -> bool {
    let first_component = path
        .trim_start_matches('/')
        .split('/')
        .next()
        .unwrap_or_default();
    VIEW_URL_RESERVED_NAMES.contains(&first_component)
}

#[cfg(test)]
mod tests {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter};

    use super::*;
    use crate::{
        callisto::{mega_refs, mega_tree},
        common::utils::MEGA_BRANCH_NAME,
        config::{MonoConfig, testing::isolated_config},
        jupiter::{
            service::{git_service::GitService, mono_service::MonoService},
            storage::object_storage::mock_object_storage,
            tests::test_storage_with_config,
        },
    };

    async fn storage_for_view_reserved_startup(
        temp_dir: &tempfile::TempDir,
        views_enabled: bool,
    ) -> Storage {
        let mut config = isolated_config(temp_dir.path().join("config"));
        config.views.enabled = views_enabled;
        config.database.db_url = "postgres://u:hp08-canary-secret@127.0.0.1:1/x".to_string();
        let mut storage = test_storage_with_config(temp_dir.path(), config).await;
        storage.mono_service = MonoService {
            mono_storage: storage.mono_storage(),
            git_service: GitService {
                obj_storage: mock_object_storage(),
            },
        };
        storage
    }

    async fn initialize_view_reserved_storage(storage: &Storage, mono_config: &MonoConfig) {
        storage
            .mono_service
            .init_monorepo(mono_config)
            .await
            .expect("initialize test monorepo");
    }

    async fn save_view_reserved_ref(storage: &Storage, path: &str, ref_name: &str, is_cl: bool) {
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    path,
                    ref_name.to_string(),
                    "a".repeat(40),
                    "b".repeat(40),
                    is_cl,
                ),
                None,
            )
            .await
            .expect("save view-reserved reference");
    }

    #[test]
    fn test_calculate_db_concurrency_limit() {
        // Normal case: 50% of 16 = 8
        assert_eq!(calculate_db_concurrency_limit(16, 50, 4), 8);

        // Min bound: 50% of 5 = 2.5 -> clamped to min 4
        assert_eq!(calculate_db_concurrency_limit(5, 50, 4), 4);

        // Max bound: 50% of 100 = 50 (within bounds)
        assert_eq!(calculate_db_concurrency_limit(100, 50, 4), 50);

        // Edge case: small connection pool
        assert_eq!(calculate_db_concurrency_limit(4, 50, 4), 4);

        // Edge case: very small connection pool (cannot exceed max_connections)
        assert_eq!(calculate_db_concurrency_limit(2, 50, 4), 2);
    }

    #[test]
    fn test_get_recommended_batch_concurrency() {
        // Create a mock Storage for testing
        let storage = Storage::mock();

        // The mock config should have default max_connection = 16
        let concurrency = storage.get_recommended_batch_concurrency();

        // Should be 50% of 16 = 8
        assert_eq!(concurrency, 8);
    }

    #[test]
    fn storage_config_reads_current_config_handle_snapshot() {
        let storage = Storage::mock();
        let handle = storage.config_handle();
        let mut candidate = storage.config().as_ref().clone();
        candidate.log.level = "debug".to_string();

        handle.reload(candidate).expect("reload should apply");

        assert_eq!(storage.config().log.level, "debug");
    }

    #[tokio::test]
    async fn view_reserved_startup_rejects_conflicts() {
        let root_tree_temp = tempfile::tempdir().expect("root tree tempdir");
        let root_tree_storage = storage_for_view_reserved_startup(&root_tree_temp, true).await;
        let root_tree_config = MonoConfig {
            root_dirs: vec!["project".to_string(), ".view".to_string()],
            ..Default::default()
        };
        initialize_view_reserved_storage(&root_tree_storage, &root_tree_config).await;

        let error = root_tree_storage
            .check_view_reserved_startup()
            .await
            .expect_err("reserved root tree entry must fail startup");
        let error = error.to_string();
        assert!(error.contains("root tree entry \".view\""), "{error}");
        assert!(error.contains("[views] enabled = false"), "{error}");
        assert!(error.contains("docs/configuration.md"), "{error}");
        assert!(error.contains("View reserved names"), "{error}");
        assert!(!error.contains("hp08-canary-secret"), "{error}");

        let refs_temp = tempfile::tempdir().expect("refs tempdir");
        let refs_storage = storage_for_view_reserved_startup(&refs_temp, true).await;
        initialize_view_reserved_storage(&refs_storage, &MonoConfig::default()).await;
        save_view_reserved_ref(&refs_storage, "/.view", MEGA_BRANCH_NAME, false).await;
        save_view_reserved_ref(&refs_storage, "/.filter/x", "refs/cl/filter", true).await;
        save_view_reserved_ref(&refs_storage, ".view/x", "refs/scp/raw", true).await;

        let error = refs_storage
            .check_view_reserved_startup()
            .await
            .expect_err("reserved refs must fail startup")
            .to_string();
        for path in ["/.view", "/.filter/x", ".view/x"] {
            assert!(
                error.contains(&format!("mega_refs path {path:?}")),
                "{error}"
            );
        }
        assert!(error.contains("[views] enabled = false"), "{error}");
        assert!(error.contains("docs/configuration.md"), "{error}");
        assert!(error.contains("View reserved names"), "{error}");
        assert!(!error.contains("hp08-canary-secret"), "{error}");

        let unreadable_temp = tempfile::tempdir().expect("unreadable tempdir");
        let unreadable_storage = storage_for_view_reserved_startup(&unreadable_temp, true).await;
        initialize_view_reserved_storage(&unreadable_storage, &MonoConfig::default()).await;
        let root_ref = unreadable_storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .expect("find root ref")
            .expect("root ref exists");
        mega_tree::Entity::delete_many()
            .filter(mega_tree::Column::TreeId.eq(root_ref.ref_tree_hash))
            .exec(unreadable_storage.mono_storage().get_connection())
            .await
            .expect("delete root tree");
        unreadable_storage
            .check_view_reserved_startup()
            .await
            .expect_err("missing root tree must fail closed");

        let no_root_temp = tempfile::tempdir().expect("no-root tempdir");
        let no_root_storage = storage_for_view_reserved_startup(&no_root_temp, true).await;
        save_view_reserved_ref(&no_root_storage, "/.filter/x", "refs/no-root", false).await;
        let error = no_root_storage
            .check_view_reserved_startup()
            .await
            .expect_err("reserved refs must be scanned without a root tree")
            .to_string();
        assert!(error.contains("mega_refs path \"/.filter/x\""), "{error}");
        assert!(!error.contains("root tree entry"), "{error}");
        assert!(error.contains("[views] enabled = false"), "{error}");
        assert!(error.contains("docs/configuration.md"), "{error}");
        assert!(error.contains("View reserved names"), "{error}");
        assert!(!error.contains("hp08-canary-secret"), "{error}");
    }

    #[tokio::test]
    async fn view_reserved_startup_passes() {
        let disabled_temp = tempfile::tempdir().expect("disabled tempdir");
        let disabled_storage = storage_for_view_reserved_startup(&disabled_temp, false).await;
        let disabled_config = MonoConfig {
            root_dirs: vec!["project".to_string(), ".view".to_string()],
            ..Default::default()
        };
        initialize_view_reserved_storage(&disabled_storage, &disabled_config).await;
        save_view_reserved_ref(&disabled_storage, "/.filter/x", "refs/disabled", false).await;
        disabled_storage
            .check_view_reserved_startup()
            .await
            .expect("disabled views bypass reserved-name startup checks");

        let enabled_temp = tempfile::tempdir().expect("enabled tempdir");
        let enabled_storage = storage_for_view_reserved_startup(&enabled_temp, true).await;
        let enabled_config = MonoConfig {
            root_dirs: vec![
                ".viewer".to_string(),
                ".filters".to_string(),
                ".View".to_string(),
                "project".to_string(),
            ],
            ..Default::default()
        };
        initialize_view_reserved_storage(&enabled_storage, &enabled_config).await;
        for path in ["/project/.view", "/.viewer/x", "/.filters/x", "/.View/x"] {
            save_view_reserved_ref(&enabled_storage, path, "refs/allowed", false).await;
        }
        enabled_storage
            .check_view_reserved_startup()
            .await
            .expect("non-reserved names must be allowed");
    }
}

/// The read surface an audit command gets (UN-30).
///
/// [`Storage::new_with_connection`] is not usable for reading: it assembles
/// every service in the system, several of which exist to write. That is not
/// something an audit should carry.
///
/// So this is built from the pieces a read actually needs and nothing else. It
/// is deliberately small: what an audit reads is the authorization source in the
/// monorepo root, which takes the mono storage to resolve the ref and tree and
/// the object store to fetch the blob. Adding more later should mean adding a
/// read someone needs, not restoring the full assembly.
#[derive(Clone)]
pub struct ReadOnlyStorage {
    base: BaseStorage,
    mono_storage: MonoStorage,
    git_service: GitService,
    config: Arc<Config>,
}

impl ReadOnlyStorage {
    /// Assemble over an existing read-only connection.
    ///
    /// The connection is the caller's: `ReadOnlyContext` builds it through
    /// [`init::read_only_database_connection`], so no migration runs and the
    /// server rejects writes. Nothing here writes either, which is the point —
    /// the database-level guarantee is the backstop, not the reason.
    pub fn new(
        config: Arc<Config>,
        connection: Arc<DatabaseConnection>,
        object_store: MegaObjectStorageWrapper,
    ) -> Self {
        let base = BaseStorage::new(connection);
        Self {
            mono_storage: MonoStorage { base: base.clone() },
            git_service: GitService {
                obj_storage: object_store,
            },
            base,
            config,
        }
    }

    pub fn config(&self) -> Arc<Config> {
        self.config.clone()
    }

    pub fn mono_storage(&self) -> &MonoStorage {
        &self.mono_storage
    }

    pub fn git_service(&self) -> &GitService {
        &self.git_service
    }

    pub fn base(&self) -> &BaseStorage {
        &self.base
    }

    /// Read the in-repo authorization source from the monorepo root.
    ///
    /// This is the read the audit exists to perform, and it is the same walk the
    /// server does at startup — root ref, root tree, the named blob — so the
    /// audit describes the file the server would actually load rather than a
    /// separately-derived idea of it.
    pub async fn read_authz_source(&self) -> Result<String, MegaError> {
        use git_internal::internal::object::tree::Tree;

        use crate::{
            callisto::mega_tree, contract::policy::entitystore::MEGA_CEDAR_PATH,
            jupiter::utils::converter::FromMegaModel,
        };

        let root_ref = self
            .mono_storage
            .get_main_ref("/")
            .await?
            .ok_or_else(|| MegaError::Other("Root ref not found".into()))?;
        let root_tree: mega_tree::Model = self
            .mono_storage
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await?
            .ok_or_else(|| MegaError::Other("Root tree not found".into()))?;
        let root_tree = Tree::from_mega_model(root_tree);

        let file_name = MEGA_CEDAR_PATH.trim_start_matches('/');
        let blob = root_tree
            .tree_items
            .iter()
            .find(|item| item.name == file_name)
            .ok_or_else(|| MegaError::Other(format!("{file_name} not found in root directory")))?;

        let bytes = self
            .git_service
            .get_object_as_bytes(&blob.id.to_string())
            .await?;
        String::from_utf8(bytes).map_err(|e| MegaError::Other(format!("UTF-8 decode failed: {e}")))
    }
}
