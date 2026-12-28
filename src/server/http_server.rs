use std::{
    future::Future,
    net::SocketAddr,
    pin::Pin,
    str::FromStr,
    sync::Arc,
    task::{Context, Poll},
};

use axum::{
    Router, ServiceExt,
    body::Body,
    extract::{DefaultBodyLimit, FromRef},
    http::{self, Request, Uri},
    middleware,
    response::Response,
    routing::any,
};
use http::{HeaderName, HeaderValue, Method};
use tokio::{sync::watch, task::JoinHandle};
use tokio_util::sync::CancellationToken;
use tower::{Layer, Service};
use tower_http::{
    cors::CorsLayer,
    decompression::{RequestDecompression, RequestDecompressionLayer},
    trace::TraceLayer,
};
use url::form_urlencoded;
use utoipa::OpenApi;
use utoipa_axum::router::OpenApiRouter;
use utoipa_swagger_ui::SwaggerUi;

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::ApiDoc,
        api_router::{self},
        oauth::{api_store::BrowserSessionStore, website_session_store::WebsiteSessionStore},
        router::{lfs_router, oci_router, snapshot_router},
    },
    ceres::{
        api_service::{cache::GitObjectCache, state::ProtocolApiState},
        protocol::ServiceType,
    },
    common::errors::{MegaError, MegaResult, ProtocolError},
    config::{
        ArtifactGcConfig, BuckConfig, Config, PushAuth, PushPolicy,
        reload::{ConfigReloadReport, ConfigReloadSubscriber},
    },
    context::AppContext,
    contract::{
        git_protocol::{
            InfoRefsParams,
            path::{RepoLocator, classify_repo_locator},
        },
        policy::{
            enforcement::Enforcement,
            entitystore::{MEGA_CEDAR_PATH, SharedEntityStore},
            guard::cedar_guard::cedar_guard,
        },
    },
    jupiter::{
        service::{
            artifact_service::ArtifactService,
            view_worker::{production_round, spawn_view_worker_with_round},
        },
        storage::Storage,
    },
    server::{CommonHttpOptions, health, trace_context},
};

#[derive(Debug, Clone, PartialEq, Eq)]
struct BuckCleanupTaskConfig {
    enabled: bool,
    cleanup_interval: u64,
    completed_retention_days: u32,
}

impl BuckCleanupTaskConfig {
    fn from_config(config: &Config) -> Self {
        Self::from_buck_config(config.buck.clone().unwrap_or_default())
    }

    fn from_buck_config(config: BuckConfig) -> Self {
        Self {
            enabled: config.enable_session_cleanup,
            cleanup_interval: config.cleanup_interval,
            completed_retention_days: config.completed_retention_days,
        }
    }

    fn interval_secs(&self) -> u64 {
        self.cleanup_interval.max(1)
    }
}

#[derive(Debug, Clone)]
struct BuckCleanupTaskControl {
    sender: watch::Sender<BuckCleanupTaskConfig>,
}

impl BuckCleanupTaskControl {
    fn new(config: BuckCleanupTaskConfig) -> Self {
        let (sender, _) = watch::channel(config);
        Self { sender }
    }

    fn current(&self) -> BuckCleanupTaskConfig {
        self.sender.borrow().clone()
    }

    fn subscribe(&self) -> watch::Receiver<BuckCleanupTaskConfig> {
        self.sender.subscribe()
    }

    fn set_config(&self, config: BuckCleanupTaskConfig) {
        self.sender.send_replace(config);
    }
}

fn config_reload_buck_cleanup_subscriber(
    control: BuckCleanupTaskControl,
) -> ConfigReloadSubscriber {
    let apply_control = control.clone();
    ConfigReloadSubscriber::new(
        "buck_cleanup_task",
        move |next, report| apply_buck_cleanup_config(&apply_control, next, report),
        move |current, report| apply_buck_cleanup_config(&control, current, report),
    )
}

fn apply_buck_cleanup_config(
    control: &BuckCleanupTaskControl,
    config: &Config,
    report: &ConfigReloadReport,
) -> Result<(), MegaError> {
    if report
        .applied_fields
        .iter()
        .any(|field| field.starts_with("buck."))
    {
        control.set_config(BuckCleanupTaskConfig::from_config(config));
    }

    Ok(())
}

#[derive(Debug, Clone)]
struct ArtifactGcTaskControl {
    sender: watch::Sender<ArtifactGcConfig>,
}

impl ArtifactGcTaskControl {
    fn new(config: ArtifactGcConfig) -> Self {
        let (sender, _) = watch::channel(config);
        Self { sender }
    }

    fn current(&self) -> ArtifactGcConfig {
        self.sender.borrow().clone()
    }

    fn subscribe(&self) -> watch::Receiver<ArtifactGcConfig> {
        self.sender.subscribe()
    }

    fn set_config(&self, config: ArtifactGcConfig) {
        self.sender.send_replace(config);
    }
}

fn config_reload_artifact_gc_subscriber(control: ArtifactGcTaskControl) -> ConfigReloadSubscriber {
    let apply_control = control.clone();
    ConfigReloadSubscriber::new(
        "artifact_gc_task",
        move |next, report| apply_artifact_gc_config(&apply_control, next, report),
        move |current, report| apply_artifact_gc_config(&control, current, report),
    )
}

fn apply_artifact_gc_config(
    control: &ArtifactGcTaskControl,
    config: &Config,
    report: &ConfigReloadReport,
) -> Result<(), MegaError> {
    if report
        .applied_fields
        .iter()
        .any(|field| field.starts_with("artifacts_gc."))
    {
        control.set_config(config.artifacts_gc.clone());
    }

    Ok(())
}

/// Spawns a background task to clean up expired Buck upload sessions.
///
/// Returns `None` if cleanup is disabled in configuration.
fn spawn_cleanup_task(
    ctx: AppContext,
    token: CancellationToken,
) -> Result<Option<JoinHandle<()>>, MegaError> {
    let cfg = BuckCleanupTaskConfig::from_config(&ctx.storage.config());
    if !cfg.enabled {
        return Ok(None);
    }

    let control = BuckCleanupTaskControl::new(cfg);
    ctx.config_handle
        .subscribe(config_reload_buck_cleanup_subscriber(control.clone()))?;
    let mut config_updates = control.subscribe();
    let cleanup_storage = ctx.storage.clone();

    Ok(Some(tokio::spawn(async move {
        let mut cfg = control.current();
        let mut ticker = tokio::time::interval(std::time::Duration::from_secs(cfg.interval_secs()));
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut accepts_config_updates = true;

        tracing::info!(
            interval_secs = cfg.interval_secs(),
            completed_retention_days = cfg.completed_retention_days,
            "Buck upload session cleanup task started"
        );

        loop {
            tokio::select! {
                changed = config_updates.changed(), if accepts_config_updates => {
                    match changed {
                        Ok(()) => {
                            let updated = config_updates.borrow().clone();
                            let interval_changed = updated.interval_secs() != cfg.interval_secs();
                            cfg = updated;
                            if interval_changed {
                                ticker = tokio::time::interval(std::time::Duration::from_secs(
                                    cfg.interval_secs(),
                                ));
                                ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                            }
                            tracing::info!(
                                enabled = cfg.enabled,
                                interval_secs = cfg.interval_secs(),
                                completed_retention_days = cfg.completed_retention_days,
                                "Buck upload session cleanup task config updated"
                            );
                        }
                        Err(_) => {
                            accepts_config_updates = false;
                            tracing::warn!(
                                "Buck upload session cleanup task config update channel closed; continuing with last config"
                            );
                        }
                    }
                }
                _ = ticker.tick(), if cfg.enabled => {
                    match cleanup_storage
                        .buck_storage()
                        .delete_expired_sessions(cfg.completed_retention_days)
                        .await
                    {
                        Ok(count) => {
                            if count > 0 {
                                tracing::info!(
                                    "Buck upload cleanup: deleted {} expired sessions",
                                    count
                                );
                            }
                        }
                        Err(e) => {
                            tracing::error!(
                                "Buck upload cleanup failed: {}. Will retry in next interval.",
                                e
                            );
                        }
                    }
                }
                _ = token.cancelled() => {
                    tracing::info!("Buck upload cleanup task received shutdown signal");
                    break;
                }
            }
        }

        tracing::info!("Buck upload cleanup task stopped gracefully");
    })))
}

/// Background GC for `artifact_objects` with no manifest references (`docs/artifacts-protocol.md` §10.6).
fn spawn_artifact_gc_task(
    ctx: AppContext,
    token: CancellationToken,
) -> Result<Option<JoinHandle<()>>, MegaError> {
    let cfg = ctx.storage.config().artifacts_gc.clone();
    if !ctx.storage.config().artifacts.enabled || !cfg.enable {
        return Ok(None);
    }

    let control = ArtifactGcTaskControl::new(cfg);
    ctx.config_handle
        .subscribe(config_reload_artifact_gc_subscriber(control.clone()))?;
    let mut config_updates = control.subscribe();
    let service: ArtifactService = ctx.storage.artifact_service.clone();

    Ok(Some(tokio::spawn(async move {
        let mut cfg = control.current();
        let mut ticker =
            tokio::time::interval(std::time::Duration::from_secs(cfg.interval_secs.max(1)));
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut accepts_config_updates = true;

        tracing::info!(
            interval_secs = cfg.interval_secs.max(1),
            grace_secs = cfg.grace_secs,
            batch_limit = cfg.batch_limit.max(1),
            "artifact_objects GC task started"
        );

        loop {
            tokio::select! {
                changed = config_updates.changed(), if accepts_config_updates => {
                    match changed {
                        Ok(()) => {
                            let updated = config_updates.borrow().clone();
                            let interval_changed =
                                updated.interval_secs.max(1) != cfg.interval_secs.max(1);
                            cfg = updated;
                            if interval_changed {
                                ticker = tokio::time::interval(std::time::Duration::from_secs(
                                    cfg.interval_secs.max(1),
                                ));
                                ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                            }
                            tracing::info!(
                                enabled = cfg.enable,
                                interval_secs = cfg.interval_secs.max(1),
                                grace_secs = cfg.grace_secs,
                                batch_limit = cfg.batch_limit.max(1),
                                "artifact_objects GC task config updated"
                            );
                        }
                        Err(_) => {
                            accepts_config_updates = false;
                            tracing::warn!(
                                "artifact_objects GC task config update channel closed; continuing with last config"
                            );
                        }
                    }
                }
                _ = ticker.tick(), if cfg.enable => {
                    let grace = std::time::Duration::from_secs(cfg.grace_secs);
                    let batch_limit = cfg.batch_limit.max(1);
                    match service
                        .gc_unreferenced_artifact_objects_once(grace, batch_limit)
                        .await
                    {
                        Ok(s) if s.deleted > 0 || s.candidates > 0 => {
                            tracing::info!(
                                candidates = s.candidates,
                                deleted = s.deleted,
                                skipped_still_referenced = s.skipped_still_referenced,
                                storage_delete_errors = s.storage_delete_errors,
                                db_delete_errors = s.db_delete_errors,
                                "artifact_objects GC tick"
                            );
                        }
                        Ok(_) => {}
                        Err(e) => tracing::error!(error = %e, "artifact_objects GC tick failed"),
                    }
                }
                _ = token.cancelled() => {
                    tracing::info!("artifact_objects GC task received shutdown signal");
                    break;
                }
            }
        }

        tracing::info!("artifact_objects GC task stopped gracefully");
    })))
}

fn spawn_view_worker_task(
    storage: Storage,
    token: CancellationToken,
) -> Result<Option<JoinHandle<()>>, MegaError> {
    spawn_view_worker_with_round(storage, token, production_round())
}

fn spawn_chunk_map_retention_task(
    storage: Storage,
    token: CancellationToken,
    available: bool,
) -> Option<JoinHandle<()>> {
    if !available {
        return None;
    }
    Some(tokio::spawn(async move {
        let mut interval = tokio::time::interval(std::time::Duration::from_secs(30));
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                _=token.cancelled()=>break,
                _=interval.tick()=>{
                    // Cancellation drops the real maintenance future. Claims
                    // are durable, so interrupted backend operations replay.
                    tokio::select! {
                        _=token.cancelled()=>break,
                        result=async {
                            storage.chunk_maps().await?.maintain(&storage.git_service.obj_storage,64).await
                        }=>if let Err(error)=result {tracing::warn!(?error,"bounded chunk-map retention tick failed");}
                    }
                }
            }
        }
    }))
}

/// Periodic MST/2 mark audit and GC replay (spec 10 §6) for the durable
/// retention graph. The default `NoopReaper` keeps DELETING nodes in place,
/// so the replay only finishes work a physical reaper started.
fn spawn_retention_maintenance_task(
    storage: &Storage,
    token: CancellationToken,
) -> Option<JoinHandle<()>> {
    let config = storage.config();
    if !config.mst2.enabled
        || !config.mst2.publication_enabled
        || config.database.db_type != "postgres"
    {
        return None;
    }
    use crate::jupiter::storage::base_storage::StorageConnector;
    let repository = crate::jupiter::storage::mst2_retention::PostgresRetentionRepository::new(
        storage.mono_storage().get_connection().clone(),
    );
    let reaper: std::sync::Arc<dyn crate::ceres::snapshot::retention::Reaper> =
        std::sync::Arc::new(crate::ceres::snapshot::retention::NoopReaper);
    Some(
        crate::jupiter::storage::mst2_retention_maintenance::RetentionGcReplayer::new(
            repository, reaper,
        )
        .spawn(std::time::Duration::from_secs(600), token),
    )
}

/// Spawn the outbound GitHub sync worker task at the HTTP service startup
/// boundary (`OX-47` AC-1). `AppContext::new` only injects the passive
/// `GithubSyncWorker` holder; background execution starts exclusively here.
pub(crate) fn spawn_github_sync_worker_task(
    ctx: &AppContext,
    token: CancellationToken,
) -> Option<JoinHandle<()>> {
    let worker = ctx.github_sync_worker.clone()?;
    tracing::info!("Starting outbound github_sync worker task");
    Some(worker.spawn_background(
        token,
        crate::ceres::github_sync::worker::DEFAULT_WORKER_POLL_INTERVAL,
    ))
}

static GITHUB_SYNC_POLLER_ACTIVE: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

/// Spawn the single periodic Q4 GitHub sync poller task at the HTTP service
/// startup boundary (`OX-59` AC-1..AC-3).
///
/// Consumes `OX-95`'s [`PollTickSelector`] ticks, dispatches each eligible
/// binding to `OX-121`/`OX-132`'s `run_poll_round`, enforces singleton startup
/// via `GITHUB_SYNC_POLLER_ACTIVE`, and returns `None` when disabled or
/// already running.
pub fn spawn_github_sync_poller_task(
    ctx: &AppContext,
    token: CancellationToken,
) -> Option<JoinHandle<()>> {
    let sync_cfg = ctx.storage.config().github_sync.clone();
    if !sync_cfg.enabled || sync_cfg.bindings.is_empty() {
        return None;
    }
    let cursor_storage = crate::jupiter::storage::github_sync_cursor::GithubSyncCursorStorage::new(
        ctx.storage.mono_storage().base.clone(),
    );
    let poller = Arc::new(
        crate::ceres::github_sync::poller::GithubSyncPollerService::new(
            sync_cfg,
            cursor_storage,
            Some(ctx.storage.storage_event_emitter.clone()),
        ),
    );
    let handle = poller.spawn_background_with_singleton(token, Some(&GITHUB_SYNC_POLLER_ACTIVE))?;
    tracing::info!("Starting periodic github_sync Q4 poller task");
    Some(handle)
}

/// Returns a future that completes when the cancellation token is triggered.
async fn shutdown_signal(token: CancellationToken) {
    token.cancelled().await;
}

#[cfg(unix)]
fn termination_signal(
    kind: tokio::signal::unix::SignalKind,
) -> Result<impl Future<Output = ()>, MegaError> {
    let mut stream = tokio::signal::unix::signal(kind)
        .map_err(|e| MegaError::Other(format!("HTTP signal registration failed: {e}")))?;
    Ok(async move {
        stream.recv().await;
    })
}

async fn service_shutdown(token: &CancellationToken, terminate: impl Future<Output = ()>) {
    tokio::select! {
        _ = token.cancelled() => {}
        _ = tokio::signal::ctrl_c() => {}
        _ = terminate => {}
    }
}

fn broadcast_shutdown(
    shutdown_token: &CancellationToken,
    notification_shutdown: &CancellationToken,
) {
    shutdown_token.cancel();
    notification_shutdown.cancel();
}

/// Read the in-repo authorization data source `/.mega_cedar.json` from the root
/// tree (ADR-UN-02).
async fn load_mega_cedar_json(
    storage: &crate::jupiter::storage::Storage,
) -> Result<String, MegaError> {
    let mono_storage = storage.mono_storage();
    let root_ref = mono_storage
        .get_main_ref("/")
        .await?
        .ok_or_else(|| MegaError::Other("Root ref not found".into()))?;
    let root_tree = crate::jupiter::utils::converter::tree_from_mega_model_with_kind(
        mono_storage
            .get_tree_by_hash(&root_ref.ref_tree_hash)
            .await?
            .ok_or_else(|| MegaError::Other("Root tree not found".into()))?,
        storage.config().monorepo.object_hash_kind()?,
    )?;
    let file_name = MEGA_CEDAR_PATH.trim_start_matches('/');
    let blob_item = root_tree
        .tree_items
        .iter()
        .find(|item| item.name == file_name)
        .ok_or_else(|| MegaError::Other(format!("{file_name} not found in root directory")))?;
    let blob_hash = blob_item.id.to_string();
    let content_bytes = storage.git_service.get_object_as_bytes(&blob_hash).await?;
    String::from_utf8(content_bytes)
        .map_err(|e| MegaError::Other(format!("UTF-8 decode failed: {e}")))
}

/// First-build the shared authorization snapshot before binding the HTTP
/// listener (UN-02). `off` is a no-op; a failed first build fails startup.
pub(crate) async fn ensure_authz_first_build(
    shared: &SharedEntityStore,
    storage: &crate::jupiter::storage::Storage,
    enforcement: Enforcement,
) -> Result<(), MegaError> {
    if !enforcement.builds() {
        return Ok(());
    }
    let json = load_mega_cedar_json(storage).await?;
    shared
        .ensure(&json)
        .map_err(|e| MegaError::Other(format!("authorization first-build failed: {e}")))?;
    Ok(())
}

fn spawn_authz_sync_task(
    storage: Storage,
    shutdown: CancellationToken,
    enforcement: Enforcement,
) -> Option<JoinHandle<()>> {
    if !enforcement.builds() {
        return None;
    }
    Some(tokio::spawn(async move {
        use crate::{
            contract::policy::notify::{
                AUTHZ_BARRIER_TIMEOUT, ensure_authz_snapshot_caught_up, refresh_from_latest_root,
            },
            jupiter::storage::{
                base_storage::StorageConnector, push_queue_storage::PushQueueStorage,
            },
        };
        let mut interval = tokio::time::interval(std::time::Duration::from_secs(3));
        let mut last_root_tree: Option<String> = None;
        loop {
            tokio::select! {
                _ = shutdown.cancelled() => break,
                _ = interval.tick() => {
                    let mono = storage.mono_storage();
                    match mono.get_main_ref("/").await {
                        Ok(Some(root)) if last_root_tree.as_deref() != Some(root.ref_tree_hash.as_str()) => {
                            storage.entity_store().mark_dirty();
                            match refresh_from_latest_root(&storage).await {
                                Ok(()) if !storage.entity_store().is_dirty() => last_root_tree = Some(root.ref_tree_hash),
                                Ok(()) => tracing::warn!("root authorization ACL unavailable"),
                                Err(error) => tracing::warn!(%error, "authorization root refresh failed"),
                            }
                        }
                        Ok(Some(_)) => {},
                        Ok(None) => { storage.entity_store().mark_dirty(); tracing::warn!("authorization root ref missing"); },
                        Err(error) => { storage.entity_store().mark_dirty(); tracing::warn!(%error, "authorization root poll failed"); },
                    }
                    match PushQueueStorage::load_published_version(mono.get_connection()).await {
                        Ok(version) if version > storage.entity_store().local_published_version() || storage.entity_store().is_dirty() => {
                            if let Err(error) = ensure_authz_snapshot_caught_up(&storage, AUTHZ_BARRIER_TIMEOUT).await {
                                storage.entity_store().mark_dirty();
                                tracing::warn!(%error, "authorization snapshot synchronization failed");
                            }
                        }
                        Ok(_) => {},
                        Err(error) => {
                            storage.entity_store().mark_dirty();
                            tracing::warn!(%error, "authorization version poll failed");
                        }
                    }
                }
            }
        }
    }))
}

/// Bound on the graceful drain of in-flight connections after a shutdown
/// signal; on expiry the pinned `Serve` is dropped, which genuinely stops the
/// server. Matches the cleanup-task timeout idiom.
const SERVER_DRAIN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);

const AUTHZ_SYNC_SHUTDOWN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10);
const WORKER_JOIN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);
const SHUTDOWN_SLACK: std::time::Duration = std::time::Duration::from_secs(5);

/// Worker joins run concurrently, but follow authz sync and connection draining.
pub(crate) fn http_shutdown_grace_budget(
    config: &Config,
    readiness_delay: std::time::Duration,
) -> std::time::Duration {
    readiness_delay
        .saturating_add(AUTHZ_SYNC_SHUTDOWN_TIMEOUT)
        .saturating_add(SERVER_DRAIN_TIMEOUT)
        .saturating_add(WORKER_JOIN_TIMEOUT)
        .saturating_add(std::time::Duration::from_secs(
            config.storage_events.shutdown_grace_seconds,
        ))
        .saturating_add(SHUTDOWN_SLACK)
}

async fn prepare_http(
    ctx: AppContext,
    options: CommonHttpOptions,
) -> Result<(tokio::net::TcpListener, Router, Enforcement, bool), MegaError> {
    crate::config::validate::require_oauth_for_http_service(ctx.storage.config().as_ref())?;
    warn_if_unauthenticated_push(ctx.storage.config().as_ref());

    // TP-15 / 4.1 ②③⑥: open CLs, last_policy vs non-terminal rows, watermark reset.
    ctx.storage.prepare_push_policy_startup().await?;
    ctx.storage.check_view_reserved_startup().await?;
    ctx.storage.check_mst2_reclamation_startup()?;
    let chunk_map_retention_available = if ctx.storage.config().mst2.enabled {
        // Detect the actual backend capability. Unsupported CHUNK retention
        // must not disable other snapshot objects or generic HTTP serving.
        match tokio::time::timeout(
            std::time::Duration::from_secs(30),
            ctx.storage
                .git_service
                .obj_storage
                .inner
                .chunk_map_receipt_inventory(),
        )
        .await
        {
            Ok(Err(crate::orbit_api::error::IoOrbitError::ChunkMapRetentionUnsupported)) => {
                tracing::info!(
                    "CHUNK cold admission and maintenance unavailable for this backing store; other snapshot routes remain available"
                );
                false
            }
            _ => {
                let result = async {
                    ctx.storage
                        .chunk_maps()
                        .await?
                        .maintain(&ctx.storage.git_service.obj_storage, 64)
                        .await
                }
                .await;
                if let Err(error) = result {
                    tracing::warn!(
                        ?error,
                        "initial CHUNK retention check failed; cold admission remains fail closed"
                    );
                }
                true
            }
        }
    } else {
        false
    };

    // First-build the shared authorization snapshot before the listener binds
    // (UN-02). `off` is a no-op; a failed first build fails startup.
    let enforcement = Enforcement::parse(&ctx.storage.config().cedar.enforcement)
        .ok_or_else(|| MegaError::Other("invalid cedar.enforcement".to_string()))?;
    ensure_authz_first_build(&ctx.entity_store, &ctx.storage, enforcement).await?;

    let CommonHttpOptions { host, port } = options;
    let server_url = format!("{host}:{port}");
    let addr = SocketAddr::from_str(&server_url).map_err(|e| {
        MegaError::Other(format!("invalid HTTP listen address `{server_url}`: {e}"))
    })?;
    let listener = tokio::net::TcpListener::bind(addr).await.map_err(|e| {
        MegaError::Other(format!(
            "failed to bind HTTP listener at `{server_url}`: {e}"
        ))
    })?;

    let router = app(ctx, host, port).await?;
    Ok((listener, router, enforcement, chunk_map_retention_available))
}

pub async fn start_http(ctx: AppContext, options: CommonHttpOptions) -> MegaResult {
    start_http_with_readiness_delay(ctx, options, std::time::Duration::ZERO).await
}

// Keep polling Serve until the readiness delay expires. Sleeping without
// polling it would leave the port bound but unable to answer new probes.
pub(super) async fn begin_drain(
    server: Pin<&mut impl Future<Output = std::io::Result<()>>>,
    shutdown: &CancellationToken,
    delay: std::time::Duration,
) -> Option<std::io::Result<()>> {
    shutdown.cancel();
    if delay.is_zero() {
        return None;
    }
    tokio::select! {
        result = server => Some(result),
        _ = tokio::time::sleep(delay) => None,
    }
}

pub async fn start_http_with_readiness_delay(
    ctx: AppContext,
    options: CommonHttpOptions,
    readiness_delay: std::time::Duration,
) -> MegaResult {
    #[cfg(unix)]
    let terminate = termination_signal(tokio::signal::unix::SignalKind::terminate())?;
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    let shutdown_context = ctx.clone();
    let (listener, app, enforcement, chunk_map_retention_available) =
        crate::context::startup_stage(
            &shutdown_context.service_shutdown,
            prepare_http(ctx, options),
        )
        .await?;
    let addr = listener
        .local_addr()
        .map_err(|e| MegaError::Other(format!("HTTP listen address: {e}")))?;
    let middleware = tower::util::MapRequestLayer::new(rewrite_lfs_request_uri::<Body>);
    let app_with_middleware = middleware.layer(app);

    let shutdown_token = CancellationToken::new();
    let authz_sync_handle = spawn_authz_sync_task(
        shutdown_context.storage.clone(),
        shutdown_token.clone(),
        enforcement,
    );
    let cleanup_handle = spawn_cleanup_task(shutdown_context.clone(), shutdown_token.clone())?;
    let artifact_gc_handle =
        spawn_artifact_gc_task(shutdown_context.clone(), shutdown_token.clone())?;
    let view_worker_handle =
        spawn_view_worker_task(shutdown_context.storage.clone(), shutdown_token.clone())?;
    let chunk_map_retention_handle = spawn_chunk_map_retention_task(
        shutdown_context.storage.clone(),
        shutdown_token.clone(),
        chunk_map_retention_available,
    );
    let retention_maintenance_handle =
        spawn_retention_maintenance_task(&shutdown_context.storage, shutdown_token.clone());
    let github_sync_worker_handle =
        spawn_github_sync_worker_task(&shutdown_context, shutdown_token.clone());
    let github_sync_poller_handle =
        spawn_github_sync_poller_task(&shutdown_context, shutdown_token.clone());
    let notification_shutdown = shutdown_context.notification_shutdown.clone();
    let server_token = shutdown_token.clone();

    tracing::info!(address = %addr, "HTTP server started up");

    // Serve is polled inline — no inner task: aborting the `start_http`
    // future (multi) drops the pinned Serve and genuinely stops accepting.
    // axum's Serve implements IntoFuture rather than Future, so convert it
    // once and poll the resulting future by pin.
    let server = axum::serve(listener, app_with_middleware.into_make_service())
        .with_graceful_shutdown(shutdown_signal(server_token))
        .into_future();
    tokio::pin!(server);

    // The select arm below can complete the Serve future when the server
    // stops on its own; polling a completed future again would panic, so the
    // bounded finish reuses the stored result.
    let server_stopped;

    tokio::select! {
        _ = service_shutdown(&shutdown_context.service_shutdown, terminate) => {
            tracing::info!(?readiness_delay, "Received shutdown signal, starting graceful shutdown...");
            server_stopped = begin_drain(server.as_mut(), &shutdown_context.service_shutdown, readiness_delay).await;
        }
        result = server.as_mut() => {
            if let Err(e) = &result {
                tracing::error!("HTTP server unexpectedly stopped: {}", e);
            }
            server_stopped = Some(result);
            tracing::info!("HTTP server stopped, initiating shutdown...");
        }
    }

    tracing::info!("Broadcasting shutdown signal to all tasks...");
    broadcast_shutdown(&shutdown_token, &notification_shutdown);
    if let Some(mut handle) = authz_sync_handle
        && tokio::time::timeout(AUTHZ_SYNC_SHUTDOWN_TIMEOUT, &mut handle)
            .await
            .is_err()
    {
        handle.abort();
        tracing::warn!("authorization sync task exceeded shutdown timeout");
    }

    // Finish the server with a bounded wait: the graceful drain of in-flight
    // connections must not block the emitter drain and the receipt forever.
    let server_result: MegaResult = match server_stopped {
        Some(result) => result.map_err(|e| MegaError::Other(format!("HTTP server error: {e}"))),
        None => match tokio::time::timeout(SERVER_DRAIN_TIMEOUT, server.as_mut()).await {
            Ok(Ok(())) => {
                tracing::info!("HTTP server stopped gracefully");
                Ok(())
            }
            Ok(Err(e)) => {
                tracing::error!("HTTP server error: {}", e);
                Err(MegaError::Other(format!("HTTP server error: {e}")))
            }
            Err(_) => {
                tracing::error!(
                    "HTTP server did not stop within the drain timeout; dropping the Serve future stops it now"
                );
                Err(MegaError::Other(
                    "HTTP server did not stop within the drain timeout".to_string(),
                ))
            }
        },
    };

    let (
        cleanup_result,
        artifact_gc_result,
        view_worker_result,
        chunk_map_retention_result,
        retention_maintenance_result,
        github_sync_worker_result,
        github_sync_poller_result,
    ) = tokio::join!(
        async {
            if let Some(handle) = cleanup_handle {
                match tokio::time::timeout(WORKER_JOIN_TIMEOUT, handle).await {
                    Ok(Ok(_)) => {
                        tracing::info!("Cleanup task stopped successfully");
                        Ok(())
                    }
                    Ok(Err(e)) => {
                        tracing::error!("Cleanup task panicked: {}", e);
                        Err(())
                    }
                    Err(_) => {
                        // Timeout indicates potential deadlock or extremely slow I/O.
                        tracing::error!(
                            "Cleanup task did not stop within 30s timeout. \
                            This may indicate a deadlock or extremely slow I/O. \
                            The task will be detached and may continue running. \
                            Operators: check DB/Redis connectivity and long-running I/O; \
                            consider increasing cleanup_interval if workloads are heavy."
                        );
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(handle) = artifact_gc_handle {
                match tokio::time::timeout(WORKER_JOIN_TIMEOUT, handle).await {
                    Ok(Ok(_)) => {
                        tracing::info!("artifact_objects GC task stopped successfully");
                        Ok(())
                    }
                    Ok(Err(e)) => {
                        tracing::error!("artifact_objects GC task panicked: {}", e);
                        Err(())
                    }
                    Err(_) => {
                        tracing::error!(
                            "artifact_objects GC task did not stop within 30s timeout. The task will be detached."
                        );
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(handle) = view_worker_handle {
                match tokio::time::timeout(WORKER_JOIN_TIMEOUT, handle).await {
                    Ok(Ok(_)) => {
                        tracing::info!("view projection worker stopped successfully");
                        Ok(())
                    }
                    Ok(Err(e)) => {
                        tracing::error!("view projection worker panicked: {}", e);
                        Err(())
                    }
                    Err(_) => {
                        tracing::error!(
                            "view projection worker did not stop within 30s timeout. The task will be detached."
                        );
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(mut handle) = chunk_map_retention_handle {
                match tokio::time::timeout(WORKER_JOIN_TIMEOUT, &mut handle).await {
                    Ok(Ok(())) => Ok(()),
                    Ok(Err(error)) => {
                        tracing::error!(%error,"chunk-map retention task panicked");
                        Err(())
                    }
                    Err(_) => {
                        handle.abort();
                        let _ = handle.await;
                        tracing::error!(
                            "chunk-map retention task exceeded shutdown deadline and was aborted"
                        );
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(mut handle) = retention_maintenance_handle {
                match tokio::time::timeout(WORKER_JOIN_TIMEOUT, &mut handle).await {
                    Ok(Ok(())) => Ok(()),
                    Ok(Err(error)) => {
                        tracing::error!(%error, "MST/2 retention maintenance task panicked");
                        Err(())
                    }
                    Err(_) => {
                        handle.abort();
                        let _ = handle.await;
                        tracing::error!(
                            "MST/2 retention maintenance task exceeded shutdown deadline and was aborted"
                        );
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(handle) = github_sync_worker_handle {
                match crate::ceres::github_sync::worker::GithubSyncWorker::shutdown_and_join(
                    handle,
                    &shutdown_token,
                    crate::ceres::github_sync::worker::DEFAULT_WORKER_SHUTDOWN_TIMEOUT,
                )
                .await
                {
                    Ok(()) => {
                        tracing::info!("outbound github_sync worker stopped successfully");
                        Ok(())
                    }
                    Err(error) => {
                        tracing::error!(%error, "outbound github_sync worker shutdown error");
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        },
        async {
            if let Some(handle) = github_sync_poller_handle {
                match crate::ceres::github_sync::poller::GithubSyncPollerService::shutdown_and_join(
                    handle,
                    &shutdown_token,
                    crate::ceres::github_sync::poller::DEFAULT_POLLER_SHUTDOWN_TIMEOUT,
                )
                .await
                {
                    Ok(()) => {
                        tracing::info!("periodic github_sync Q4 poller stopped successfully");
                        Ok(())
                    }
                    Err(error) => {
                        tracing::error!(%error, "periodic github_sync Q4 poller shutdown error");
                        Err(())
                    }
                }
            } else {
                Ok(())
            }
        }
    );

    let shutdown_failed = cleanup_result.is_err()
        || artifact_gc_result.is_err()
        || view_worker_result.is_err()
        || chunk_map_retention_result.is_err()
        || retention_maintenance_result.is_err()
        || github_sync_worker_result.is_err()
        || github_sync_poller_result.is_err();
    match (shutdown_failed, &server_result) {
        (false, Ok(())) => {
            tracing::info!("Graceful shutdown completed successfully");
        }
        _ => {
            tracing::warn!("Graceful shutdown completed with some errors");
        }
    }

    // WH-13: drain the storage-event emitter on every exit from the serving
    // loop (Ctrl+C, unexpected stop, task error) — before the final result is
    // computed, so no path skips it. The completion receipt is logged by the
    // `service` cleanup tail, not here.
    shutdown_context.shutdown_storage_events().await;

    // Serving and join errors surface as the command result; a cleanup-task
    // failure without a serving error still fails the service.
    match server_result {
        Err(error) => Err(error),
        Ok(()) if shutdown_failed => Err(MegaError::Other(
            "HTTP shutdown completed with task errors".to_string(),
        )),
        Ok(()) => Ok(()),
    }
}

/// Built-in development CORS origins used when `oauth.allowed_cors_origins` is
/// unset or empty.
const DEFAULT_CORS_ORIGINS: &[&str] = &[
    "http://localhost",
    "http://app.gitmega.com",
    "http://app.gitmono.test",
];

/// Build the CORS allow-origin list: the configured `oauth.allowed_cors_origins`
/// when non-empty (invalid entries skipped with a warning), otherwise the
/// built-in development defaults. An empty/absent config never widens CORS (it
/// falls back to the defaults, not to allow-all). Configured entries are
/// validated up-front by `validate_oauth_config`, so the runtime skip is a
/// defensive belt-and-suspenders.
fn cors_allow_origins(oauth: Option<&crate::config::OAuthConfig>) -> Vec<HeaderValue> {
    let configured = oauth
        .map(|oauth| oauth.allowed_cors_origins.as_slice())
        .unwrap_or(&[]);
    if configured.is_empty() {
        return DEFAULT_CORS_ORIGINS
            .iter()
            .map(|origin| HeaderValue::from_static(origin))
            .collect();
    }
    configured
        .iter()
        .filter_map(|origin| match HeaderValue::from_str(origin) {
            Ok(value) => Some(value),
            Err(_) => {
                tracing::warn!(
                    origin = %origin,
                    "ignoring invalid oauth.allowed_cors_origins entry"
                );
                None
            }
        })
        .collect()
}

fn warn_if_unauthenticated_push(config: &Config) {
    if config.git.push_auth == Some(PushAuth::None) {
        tracing::warn!(
            "git.push_auth=none: HTTP receive-pack has no pusher identity; only use behind a trusted network boundary (loopback, Unix socket, or controlled intranet)"
        );
    }
}

/// This is the main entry for the mono server.
/// It is responsible for creating the main router and setting up the necessary middleware.
///
/// The main router is composed of three nested routers:
/// 1. The LFS router nested in the `/`:
///   - GET or PUT `/objects/:object_id`
///   - GET or PUT `/locks`
///   - POST       `/locks/verify`
///   - POST       `/locks/:id/unlock`
///   - GET        `/objects/:object_id/chunks/:chunk_id`
///   - POST       `/objects/batch`
/// 2. The API router nested in the `/api/v1`:
///   - GET        `/api/v1/status`
///   - POST       `/api/v1/create-file`
///   - GET        `/api/v1/latest-commit`
///   - GET        `/api/v1/tree/commit-info`
///   - GET        `/api/v1/tree`
///   - GET        `/api/v1/blob`
///   - GET        `/api/v1/file/blob/:object_id`
///   - GET        `/api/v1/file/tree`
///   - GET        `/api/v1/path-can-clone`
/// 3. The OAuth router nested in the `/auth`:
///   - GET        `/auth/github`
///   - GET        `/auth/authorized`
///   - GET        `/auth/logout`
/// 4. The other routers for the git protocol:
///   - GET        end of `Regex::new(r"/info/refs$")`
///   - POST       end of `Regex::new(r"/git-upload-pack$")`
///   - POST       end of `Regex::new(r"/git-receive-pack$")`
pub async fn app(ctx: AppContext, host: String, port: u16) -> Result<Router, MegaError> {
    let storage = ctx.storage;
    let config = storage.config();
    let storage_only = config.git.storage_only();
    // Trunk/storage-only omit CL/reviewer/preview-write OpenAPI; LFS is mounted
    // on both morphologies (plan-20260909 LF-02). Morphology still switches the
    // `/api/v1` subset via `routers_for(PushPolicy::Trunk)`.
    let protocol_surface = storage_only || config.monorepo.push_policy == PushPolicy::Trunk;

    let git_object_cache = Arc::new(GitObjectCache {
        connection: ctx.connection.clone(),
        prefix: std::env::var("MEGA_GIT_OBJECT_CACHE_PREFIX")
            .unwrap_or_else(|_| "git-object-rkyv:v1".to_string()),
    });

    let listen_addr = std::env::var("MEGA_HTTP__PUBLIC_BASE_URL")
        .ok()
        .map(|value| value.trim_end_matches('/').to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| format!("http://{host}:{port}"));

    let (session_store, origins) = resolve_session_store_and_origins(config.as_ref())?;

    let api_state = MonoApiServiceState {
        storage: storage.clone(),
        session_store,
        listen_addr,
        entity_store: ctx.entity_store.clone(),
        git_object_cache,
    };

    let cors = CorsLayer::new()
        .allow_origin(origins)
        .allow_headers(vec![
            http::header::AUTHORIZATION,
            http::header::CONTENT_TYPE,
            HeaderName::from_static("x-request-id"),
            HeaderName::from_static("x-trace-id"),
        ])
        .expose_headers(vec![HeaderName::from_static("x-request-id")])
        .allow_methods([
            Method::GET,
            Method::POST,
            Method::OPTIONS,
            Method::DELETE,
            Method::PUT,
        ])
        .allow_credentials(true);

    let protocol_state = api_state.clone();
    let protocol_route = || {
        let protocol_state = protocol_state.clone();
        any(move |req: Request<Body>| {
            handle_smart_protocol(req, Arc::new(ProtocolApiState::from_ref(&protocol_state)))
        })
        // Git packs arrive as one HTTP body and can be gigabytes; axum's
        // default 2 MiB body limit aborts the stream mid-upload (surfacing
        // as a 400 to the client). Size policy for these requests is the
        // git protocol layer's own (GIT_HTTP_MAX_BODY_BYTES).
        .layer(axum::extract::DefaultBodyLimit::disable())
    };

    // OCI OpenAPI stubs document `/v2/...` but must not be merged into the live
    // OpenApiRouter: those stub routes conflict with the runtime `/{*tail}`
    // dispatcher nested at `/v2` below. Merge OpenAPI paths into `api` only.
    let include_oci = config.oci.enabled;
    let (router, _) = if protocol_surface {
        OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(lfs_router::routers().with_state(api_state.clone()))
            .nest(
                "/api/v1",
                storage_only_api_v1(config.as_ref()).with_state(api_state.clone()),
            )
            .route("/healthz", axum::routing::get(health::live))
            .route("/readyz", health::readiness(ctx.service_shutdown))
            .route("/{*path}", protocol_route())
            .layer(cors)
            .layer(TraceLayer::new_for_http().make_span_with(trace_context::http_request_span))
            .layer(RequestDecompressionLayer::new())
            .layer(middleware::from_fn(trace_context::inject_trace_context))
            .with_state(api_state.clone())
            .split_for_parts()
    } else {
        OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(lfs_router::routers().with_state(api_state.clone()))
            .nest(
                "/api/v1",
                review_api_v1(config.as_ref())
                    .with_state(api_state.clone())
                    .route_layer(middleware::from_fn_with_state(
                        api_state.clone(),
                        cedar_guard,
                    )),
            )
            .route("/healthz", axum::routing::get(health::live))
            .route("/readyz", health::readiness(ctx.service_shutdown))
            .route("/{*path}", protocol_route())
            .layer(cors)
            .layer(TraceLayer::new_for_http().make_span_with(trace_context::http_request_span))
            .layer(ReviewSelectiveDecompressionLayer)
            .layer(middleware::from_fn(trace_context::inject_trace_context))
            .with_state(api_state.clone())
            .split_for_parts()
    };

    let api = build_openapi(config.as_ref());

    // Nest `/info/lfs` for both trunk/storage-only and review so Git LFS
    // discovery does not fall through to the smart-protocol catch-all.
    let info_lfs_router: Router = lfs_router::lfs_routes()
        .with_state(api_state.clone())
        .into();
    let router = router.nest("/info/lfs", info_lfs_router);

    // MST/2 snapshot surface (specs 03/04). The nest is static; handlers
    // fail closed unless `[mst2].enabled`, so toggling needs a restart.
    let router = router.nest(
        "/api/v2",
        snapshot_router::routers(api_state.clone()).with_state(api_state.clone()),
    );

    // Static `/v2/` prefix before catch-all (same pattern as `/info/lfs`).
    // Nest at `/v2/` (trailing slash): axum `nest("/v2")` matches `/v2` and
    // `/v2/{…}` but not the OCI-canonical `GET /v2/` registry ping.
    let router = if include_oci {
        let oci = oci_router::oci_routes()
            .route_layer(DefaultBodyLimit::max(config.oci.max_upload_chunk()))
            .with_state(api_state.clone());
        router.nest("/v2/", oci)
    } else {
        router
    };

    Ok(router
        .merge(SwaggerUi::new("/swagger-ui").url("/api/openapi.json", api))
        .layer(middleware::from_fn_with_state(
            storage.clone(),
            crate::contract::git_protocol::http::reject_disabled_traces,
        ))
        .layer(middleware::from_fn_with_state(
            storage,
            crate::contract::policy::guard::bot_assertion::bot_assertion_guard,
        )))
}

/// Matches the exact review `/api/v1/lfs/objects/{oid}` single-segment PUT path
/// that must bypass `RequestDecompressionLayer` (BRH-30) so both `/api/v1/lfs`
/// and `/info/lfs` aliases see unmodified `Content-Encoding` and
/// `Content-Length` headers and reject non-`identity` encodings with 415 before
/// any decompression or body buffering.
fn is_review_api_lfs_object_put(method: &Method, path: &str) -> bool {
    if *method != Method::PUT {
        return false;
    }
    let Some(oid) = path.strip_prefix("/api/v1/lfs/objects/") else {
        return false;
    };
    !oid.is_empty() && !oid.contains('/')
}

/// Bridges `RequestDecompression`'s wrapped request body type back into
/// `axum::body::Body` so the inner service only needs `Service<Request<Body>>`.
#[derive(Clone)]
struct IntoAxumBodyService<S>(S);

impl<S, B> Service<Request<B>> for IntoAxumBodyService<S>
where
    S: Service<Request<Body>>,
    B: axum::body::HttpBody<Data = bytes::Bytes> + Send + 'static,
    B::Error: Into<axum::BoxError>,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = S::Future;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.0.poll_ready(cx)
    }

    fn call(&mut self, req: Request<B>) -> Self::Future {
        self.0.call(req.map(Body::new))
    }
}

/// Review-only selective decompression layer (BRH-30): bypasses
/// `RequestDecompressionLayer` strictly for `PUT /api/v1/lfs/objects/{oid}` and
/// delegates all other review routes (including `POST /api/v1/lfs/objects/batch`
/// and `/api/v1/*`) to `RequestDecompressionLayer::new()` unchanged.
#[derive(Clone, Copy, Debug, Default)]
struct ReviewSelectiveDecompressionLayer;

impl<S: Clone> Layer<S> for ReviewSelectiveDecompressionLayer {
    type Service = ReviewSelectiveDecompressionService<S>;

    fn layer(&self, inner: S) -> Self::Service {
        let decompressed =
            RequestDecompressionLayer::new().layer(IntoAxumBodyService(inner.clone()));
        ReviewSelectiveDecompressionService {
            bypass: inner,
            decompressed,
        }
    }
}

#[derive(Clone)]
struct ReviewSelectiveDecompressionService<S> {
    bypass: S,
    decompressed: RequestDecompression<IntoAxumBodyService<S>>,
}

impl<S> Service<Request<Body>> for ReviewSelectiveDecompressionService<S>
where
    S: Service<Request<Body>, Response = Response<Body>> + Clone + Send + 'static,
    S::Future: Send + 'static,
    S::Error: Send + 'static,
{
    type Response = Response<Body>;
    type Error = S::Error;
    type Future = Pin<Box<dyn Future<Output = Result<Response<Body>, Self::Error>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        if self.bypass.poll_ready(cx)?.is_pending() {
            return Poll::Pending;
        }
        <RequestDecompression<IntoAxumBodyService<S>> as Service<Request<Body>>>::poll_ready(
            &mut self.decompressed,
            cx,
        )
    }

    fn call(&mut self, req: Request<Body>) -> Self::Future {
        if is_review_api_lfs_object_put(req.method(), req.uri().path()) {
            let fut = self.bypass.call(req);
            Box::pin(fut)
        } else {
            let fut = self.decompressed.call(req);
            Box::pin(async move { fut.await.map(|resp| resp.map(Body::new)) })
        }
    }
}

pub(crate) fn mount_views(config: &Config) -> bool {
    config.views.enabled
}

pub(crate) fn mount_oci_user_tokens(config: &Config) -> bool {
    config.git.storage_only()
        && config.oci.enabled
        && config.oci.accept_user_tokens
        && config
            .oauth
            .as_ref()
            .is_some_and(|oauth| !oauth.website_api_base_url.trim().is_empty())
}

fn resolve_session_store_and_origins(
    config: &Config,
) -> Result<(BrowserSessionStore, Vec<HeaderValue>), MegaError> {
    if config.git.storage_only() && !mount_oci_user_tokens(config) {
        return Ok((
            BrowserSessionStore::Anonymous,
            cors_allow_origins(config.oauth.as_ref()),
        ));
    }
    let oauth = config.oauth.clone().ok_or_else(|| {
        MegaError::Other("OAuth configuration is required for the HTTP service".to_string())
    })?;
    let session_store = WebsiteSessionStore::new(
        oauth.website_api_base_url.clone(),
        oauth.session_cookie_names.clone(),
    )?;
    Ok((
        BrowserSessionStore::Website(session_store),
        cors_allow_origins(Some(&oauth)),
    ))
}

pub(crate) fn storage_only_api_v1(config: &Config) -> OpenApiRouter<MonoApiServiceState> {
    let router =
        api_router::storage_only_routers_with_views(config.artifacts.enabled, mount_views(config));
    let router = api_router::merge_oci_user_tokens(router, mount_oci_user_tokens(config));
    let router = router.merge(crate::api::router::github_sync::routers());
    with_traces(router, config)
}

fn review_api_v1(config: &Config) -> OpenApiRouter<MonoApiServiceState> {
    with_traces(api_router::review_routers(config.artifacts.enabled), config)
}

fn with_traces(
    router: OpenApiRouter<MonoApiServiceState>,
    config: &Config,
) -> OpenApiRouter<MonoApiServiceState> {
    api_router::merge_traces(router, config.traces.enabled)
}

/// Assembles the runtime OpenAPI document for `config` using the exact same
/// morphology (`storage_only` / `PushPolicy::Trunk` vs `Review`), `oci`,
/// `views`, `oci.accept_user_tokens`, and `traces` rules served by [`app`].
pub(crate) fn build_openapi(config: &Config) -> utoipa::openapi::OpenApi {
    let storage_only = config.git.storage_only();
    let protocol_surface = storage_only || config.monorepo.push_policy == PushPolicy::Trunk;
    let include_oci = config.oci.enabled;
    let mut api = if protocol_surface {
        OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(lfs_router::routers())
            .nest("/api/v1", storage_only_api_v1(config))
            .split_for_parts()
            .1
    } else {
        OpenApiRouter::with_openapi(ApiDoc::openapi())
            .merge(lfs_router::routers())
            .nest("/api/v1", review_api_v1(config))
            .split_for_parts()
            .1
    };
    if include_oci {
        let (_, oci_api) = oci_router::routers().split_for_parts();
        api.merge(oci_api);
    }
    api
}

/// OpenAPI for the storage-only surface plus the traces capabilities route.
pub(crate) fn storage_only_openapi_doc_with_traces() -> utoipa::openapi::OpenApi {
    OpenApiRouter::with_openapi(ApiDoc::openapi())
        .merge(lfs_router::routers())
        .nest(
            "/api/v1",
            api_router::merge_traces(
                api_router::storage_only_routers_with_views(true, false),
                true,
            ),
        )
        .split_for_parts()
        .1
}

pub(crate) fn storage_only_openapi_doc(
    include_oci: bool,
    _include_agent_capture: bool,
    include_views: bool,
) -> utoipa::openapi::OpenApi {
    let router = OpenApiRouter::with_openapi(ApiDoc::openapi())
        .merge(lfs_router::routers())
        .nest(
            "/api/v1",
            api_router::storage_only_routers_with_views(true, include_views),
        );
    let router = if include_oci {
        router.merge(oci_router::routers())
    } else {
        router
    };
    router.split_for_parts().1
}

/// OpenAPI for `push_policy=trunk` HTTP (includes LFS merge). Same `/api/v1`
/// subset as storage-only; assembled via [`api_router::storage_only_routers_with`]
/// so the surface is keyed on morphology, not only `push_auth`.
pub(crate) fn trunk_openapi_doc(
    include_oci: bool,
    _include_agent_capture: bool,
    include_views: bool,
) -> utoipa::openapi::OpenApi {
    let router = OpenApiRouter::with_openapi(ApiDoc::openapi())
        .merge(lfs_router::routers())
        .nest(
            "/api/v1",
            api_router::storage_only_routers_with_views(true, include_views),
        );
    let router = if include_oci {
        router.merge(oci_router::routers())
    } else {
        router
    };
    router.split_for_parts().1
}

fn rewrite_lfs_request_uri<B>(mut req: Request<B>) -> Request<B> {
    // Capture the repository path prefix (the segment before `/info/lfs/`)
    // before it is stripped for routing, so LFS locks and FastCDC Media
    // handlers can namespace per repository. Empty when the request carries
    // no repo prefix. Media requires a non-empty canonical prefix (FC-07).
    let (repo_prefix, rewrite_target) = {
        let full_path = req.uri().path();
        match full_path.rfind("/info/lfs/") {
            Some(pos) => {
                let lfs_subpath = &full_path[pos..];
                let repo_prefix = full_path[..pos].to_owned();
                let rewrite = matches!(
                    classify_repo_locator(&repo_prefix),
                    Ok(RepoLocator::Path(_))
                );
                let target = if rewrite {
                    Some(if let Some(query) = req.uri().query() {
                        format!("{lfs_subpath}?{query}")
                    } else {
                        lfs_subpath.to_owned()
                    })
                } else {
                    None
                };
                (repo_prefix, target)
            }
            None => (String::new(), None),
        }
    };

    req.extensions_mut()
        .insert(lfs_router::LfsRepoContext(repo_prefix));

    if let Some(new_path_and_query) = rewrite_target {
        match Uri::builder().path_and_query(&new_path_and_query).build() {
            Ok(uri) => {
                tracing::debug!("rewrite: old uri {:?}", req.uri());
                let original =
                    crate::contract::git_protocol::http::OriginalGitHttpUri(req.uri().clone());
                req.extensions_mut().insert(original);
                *req.uri_mut() = uri;
                tracing::debug!("rewrite: new uri {:?}", req.uri());
            }
            Err(e) => {
                // Leave the URI unchanged and let downstream handlers deal with it.
                tracing::warn!(
                    "Failed to rewrite LFS URI: {}, error: {}",
                    new_path_and_query,
                    e
                );
            }
        }
    }
    req
}

fn parse_info_refs_params(query_str: &str) -> std::result::Result<InfoRefsParams, ProtocolError> {
    let mut service_count = 0;
    for (key, _) in form_urlencoded::parse(query_str.as_bytes()) {
        if key == "service" {
            service_count += 1;
        } else {
            return Err(ProtocolError::InvalidInput(format!(
                "unsupported info/refs query parameter: {key}"
            )));
        }
    }
    if service_count > 1 {
        return Err(ProtocolError::InvalidInput(
            "duplicate service parameter".to_owned(),
        ));
    }

    let params: InfoRefsParams = serde_urlencoded::from_str(query_str).map_err(|err| {
        ProtocolError::InvalidInput(format!("invalid info/refs query parameters: {err}"))
    })?;
    let service = params
        .service
        .as_deref()
        .ok_or_else(|| ProtocolError::InvalidInput("missing service parameter".to_owned()))?;
    ServiceType::from_str(service).map_err(|err| ProtocolError::InvalidInput(err.to_string()))?;
    Ok(params)
}

async fn handle_smart_protocol(
    req: Request<Body>,
    state: Arc<ProtocolApiState>,
) -> std::result::Result<Response, ProtocolError> {
    let parsed = crate::contract::git_protocol::path::parse_git_protocol_path(
        req.method(),
        req.uri().path(),
    )?;
    let views_enabled = state.storage.config().views.enabled;

    match parsed.endpoint {
        crate::contract::git_protocol::path::GitProtocolEndpoint::InfoRefs => {
            let params = parse_info_refs_params(req.uri().query().unwrap_or(""))?;
            reject_view_route(
                &parsed.locator,
                views_enabled,
                params.service.as_deref() == Some("git-receive-pack"),
            )?;
            let view = match parsed.locator {
                RepoLocator::View(locator) => Some(locator),
                RepoLocator::Path(_) => None,
            };
            crate::contract::git_protocol::http::git_info_refs(
                &state,
                params,
                parsed.repo_path,
                view,
                req.headers(),
            )
            .await
        }
        crate::contract::git_protocol::path::GitProtocolEndpoint::UploadPack => {
            reject_view_route(&parsed.locator, views_enabled, false)?;
            let view = match parsed.locator {
                RepoLocator::View(locator) => Some(locator),
                RepoLocator::Path(_) => None,
            };
            crate::contract::git_protocol::http::git_upload_pack(
                &state,
                req,
                parsed.repo_path,
                view,
            )
            .await
        }
        crate::contract::git_protocol::path::GitProtocolEndpoint::ReceivePack => {
            reject_view_route(&parsed.locator, views_enabled, true)?;
            crate::contract::git_protocol::http::git_receive_pack(&state, req, parsed.repo_path)
                .await
        }
    }
}

fn reject_view_route(
    locator: &RepoLocator,
    enabled: bool,
    receive_pack: bool,
) -> Result<(), ProtocolError> {
    if matches!(locator, RepoLocator::Path(_)) {
        Ok(())
    } else if !enabled {
        Err(ProtocolError::NotFound("view not found".to_owned()))
    } else if receive_pack {
        Err(ProtocolError::Forbidden(
            "view URLs are read-only".to_owned(),
        ))
    } else {
        Ok(())
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use std::{
        sync::{
            Arc,
            atomic::{AtomicBool, AtomicUsize, Ordering},
        },
        time::Duration,
    };

    use http::{Request, StatusCode};
    use tower::ServiceExt;

    use super::*;
    use crate::{
        api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
        ceres::api_service::cache::GitObjectCache,
        config::{PushAuth, PushPolicy},
        contract::policy::entitystore::SharedEntityStore,
        jupiter::{
            service::view_worker::{ViewWorkerRound, spawn_view_worker_with_round},
            storage::Storage,
            tests::test_storage_with_config,
        },
    };

    #[test]
    fn k8s_readiness_grace_budget_sum() {
        let root = tempfile::tempdir().unwrap();
        let mut config = isolated_config(root.path());
        assert_eq!(config.storage_events.shutdown_grace_seconds, 5);
        assert_eq!(
            http_shutdown_grace_budget(&config, Duration::ZERO),
            Duration::from_secs(80)
        );
        assert_eq!(
            http_shutdown_grace_budget(&config, Duration::from_secs(5)),
            Duration::from_secs(85)
        );
        for grace in [0, 1, 5, 10] {
            config.storage_events.shutdown_grace_seconds = grace;
            let delay = Duration::from_millis(1500);
            assert_eq!(
                http_shutdown_grace_budget(&config, delay),
                delay + Duration::from_secs(75 + grace)
            );
        }
        assert_eq!(
            http_shutdown_grace_budget(&config, Duration::MAX),
            Duration::MAX
        );
    }

    struct RoundDropFlag(Arc<AtomicBool>);

    impl Drop for RoundDropFlag {
        fn drop(&mut self) {
            self.0.store(true, Ordering::SeqCst);
        }
    }

    fn dummy_api_state() -> MonoApiServiceState {
        MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "ac-07-test".to_owned(),
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage: Storage::mock(),
        }
    }

    #[tokio::test]
    async fn views_routes_follow_enabled() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        use crate::{
            config::{PushTokenConfig, testing::isolated_config},
            jupiter::storage::base_storage::StorageConnector,
        };

        let temp = tempfile::tempdir().unwrap();
        let mut disabled = isolated_config(temp.path().join("disabled"));
        disabled.monorepo.push_policy = PushPolicy::Trunk;
        disabled.git.push_auth = Some(PushAuth::Token);
        disabled.git.ssh_receive_pack = Some(false);
        disabled.git.push_tokens = vec![PushTokenConfig {
            name: "hp15-root".to_owned(),
            token: "hp15-root-secret".to_owned(),
            paths: Some(vec!["/".to_owned()]),
        }];
        assert!(!mount_views(&disabled));
        let storage = test_storage_with_config(temp.path(), disabled.clone()).await;
        let mut state = dummy_api_state();
        state.storage = storage.clone();

        let make_app = |state: MonoApiServiceState, config: &Config, with_protocol: bool| {
            let (router, _) = OpenApiRouter::new()
                .nest("/api/v1", storage_only_api_v1(config))
                .split_for_parts();
            let router = if with_protocol {
                let protocol = Arc::new(ProtocolApiState::from_ref(&state));
                router.route(
                    "/{*path}",
                    any(move |req: Request<Body>| handle_smart_protocol(req, protocol.clone())),
                )
            } else {
                router
            };
            router.with_state(state)
        };
        for with_protocol in [false, true] {
            let app = make_app(state.clone(), &disabled, with_protocol);
            for uri in ["/api/v1/views", "/api/v1/views?wait=true"] {
                for auth in [None, Some("Bearer hp15-root-secret")] {
                    for body in [r#"{"filter_spec":":/project/a"}"#, "{"] {
                        let mut request = Request::builder()
                            .method("POST")
                            .uri(uri)
                            .header(http::header::CONTENT_TYPE, "application/json");
                        if let Some(auth) = auth {
                            request = request.header(http::header::AUTHORIZATION, auth);
                        }
                        let response = app
                            .clone()
                            .oneshot(request.body(Body::from(body)).unwrap())
                            .await
                            .unwrap();
                        assert_eq!(response.status(), StatusCode::NOT_FOUND);
                    }
                }
            }
        }
        for table in ["mega_view_filter", "mega_view", "mega_view_register_log"] {
            let row = storage
                .view_storage()
                .get_connection()
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    format!("SELECT count(*) AS total FROM {table}"),
                ))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(row.try_get::<i64>("", "total").unwrap(), 0, "{table}");
        }

        let mut enabled = disabled.clone();
        enabled.views.enabled = true;
        assert!(mount_views(&enabled));
        let enabled_storage = test_storage_with_config(temp.path(), enabled.clone()).await;
        let mut enabled_state = dummy_api_state();
        enabled_state.storage = enabled_storage;
        let app = make_app(enabled_state, &enabled, true);
        let response = app
            .oneshot(
                Request::post("/api/v1/views")
                    .header(http::header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"filter_spec":":nop"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);

        for (config, expected) in [(&disabled, false), (&enabled, true)] {
            let api = OpenApiRouter::new()
                .nest("/api/v1", storage_only_api_v1(config))
                .split_for_parts()
                .1;
            if !expected {
                assert!(
                    api.paths
                        .paths
                        .keys()
                        .all(|path| !path.starts_with("/api/v1/views"))
                );
            }
            assert_eq!(
                api.paths
                    .paths
                    .get("/api/v1/views")
                    .and_then(|item| item.post.as_ref())
                    .is_some(),
                expected
            );
        }
        for doc in [storage_only_openapi_doc, trunk_openapi_doc] {
            for expected in [false, true] {
                let api = doc(false, false, expected);
                if !expected {
                    assert!(
                        api.paths
                            .paths
                            .keys()
                            .all(|path| !path.starts_with("/api/v1/views"))
                    );
                }
                assert_eq!(
                    api.paths
                        .paths
                        .get("/api/v1/views")
                        .and_then(|item| item.post.as_ref())
                        .is_some(),
                    expected
                );
            }
        }
    }

    #[tokio::test]
    async fn disabled_does_not_register_view_queries() {
        use axum::routing::any;
        use sea_orm::{ConnectionTrait, DbBackend, Statement};

        use crate::{
            config::{PushTokenConfig, testing::isolated_config},
            jupiter::{storage::base_storage::StorageConnector, tests::test_storage_with_config},
        };

        let temp = tempfile::tempdir().unwrap();
        let mut disabled = isolated_config(temp.path().join("disabled"));
        disabled.monorepo.push_policy = PushPolicy::Trunk;
        disabled.git.push_auth = Some(PushAuth::Token);
        disabled.git.ssh_receive_pack = Some(false);
        disabled.git.push_tokens = vec![PushTokenConfig {
            name: "hp33-root".to_owned(),
            token: "hp33-root-secret".to_owned(),
            paths: Some(vec!["/".to_owned()]),
        }];
        assert!(!mount_views(&disabled));
        let storage = test_storage_with_config(temp.path(), disabled.clone()).await;
        let mut state = dummy_api_state();
        state.storage = storage.clone();
        let make_app = |state: MonoApiServiceState, config: &Config, with_protocol: bool| {
            let (router, _) = OpenApiRouter::new()
                .nest("/api/v1", storage_only_api_v1(config))
                .split_for_parts();
            let router = if with_protocol {
                let protocol = Arc::new(ProtocolApiState::from_ref(&state));
                router.route(
                    "/{*path}",
                    any(move |req: Request<Body>| handle_smart_protocol(req, protocol.clone())),
                )
            } else {
                router
            };
            router.with_state(state)
        };
        for with_protocol in [false, true] {
            let app = make_app(state.clone(), &disabled, with_protocol);
            for auth in [None, Some("Bearer hp33-root-secret")] {
                for uri in [
                    "/api/v1/views?wait=true",
                    &format!("/api/v1/views/{}", "0".repeat(64)),
                    "/api/v1/views?name=a",
                    "/api/v1/views/metrics",
                ] {
                    let mut request = if uri.contains("wait=true") {
                        Request::builder()
                            .method("POST")
                            .uri(uri)
                            .header(http::header::CONTENT_TYPE, "application/json")
                    } else {
                        Request::builder().method("GET").uri(uri)
                    };
                    if let Some(auth) = auth {
                        request = request.header(http::header::AUTHORIZATION, auth);
                    }
                    let body = if uri.contains("wait=true") {
                        Body::from(r#"{"filter_spec":":/project/a"}"#)
                    } else {
                        Body::empty()
                    };
                    let response = app
                        .clone()
                        .oneshot(request.body(body).unwrap())
                        .await
                        .unwrap();
                    assert_eq!(response.status(), StatusCode::NOT_FOUND, "{uri}");
                }
            }
        }
        for table in ["mega_view_filter", "mega_view", "mega_view_register_log"] {
            let row = storage
                .view_storage()
                .get_connection()
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    format!("SELECT count(*) AS total FROM {table}"),
                ))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(row.try_get::<i64>("", "total").unwrap(), 0, "{table}");
        }

        let mut enabled = disabled.clone();
        enabled.views.enabled = true;
        assert!(mount_views(&enabled));
        let enabled_storage = test_storage_with_config(temp.path(), enabled.clone()).await;
        let mut enabled_state = dummy_api_state();
        enabled_state.storage = enabled_storage;
        for with_protocol in [false, true] {
            let response = make_app(enabled_state.clone(), &enabled, with_protocol)
                .oneshot(
                    Request::get("/api/v1/views/metrics")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
        }
        for doc in [storage_only_openapi_doc, trunk_openapi_doc] {
            let disabled_doc = doc(false, false, false);
            assert!(
                disabled_doc
                    .paths
                    .paths
                    .keys()
                    .all(|path| !path.starts_with("/api/v1/views"))
            );
            let enabled_doc = doc(false, false, true);
            for path in ["/api/v1/views/{filter_id}", "/api/v1/views/metrics"] {
                assert!(
                    enabled_doc
                        .paths
                        .paths
                        .get(path)
                        .and_then(|item| item.get.as_ref())
                        .is_some()
                );
            }
        }
    }

    #[test]
    fn cors_origins_fall_back_to_defaults_when_unset() {
        let origins = cors_allow_origins(None);
        assert_eq!(origins.len(), DEFAULT_CORS_ORIGINS.len());
        assert!(origins.contains(&HeaderValue::from_static("http://localhost")));
    }

    #[test]
    fn cors_origins_fall_back_to_defaults_when_empty() {
        let oauth = crate::config::OAuthConfig {
            allowed_cors_origins: vec![],
            ..Default::default()
        };
        let origins = cors_allow_origins(Some(&oauth));
        assert_eq!(origins.len(), DEFAULT_CORS_ORIGINS.len());
    }

    #[test]
    fn cors_origins_use_configured_values() {
        let oauth = crate::config::OAuthConfig {
            allowed_cors_origins: vec![
                "https://app.example.com".to_string(),
                "http://localhost:3000".to_string(),
            ],
            ..Default::default()
        };
        let origins = cors_allow_origins(Some(&oauth));
        assert_eq!(
            origins,
            vec![
                HeaderValue::from_static("https://app.example.com"),
                HeaderValue::from_static("http://localhost:3000"),
            ]
        );
    }

    #[test]
    fn cors_origins_skip_invalid_configured_entries() {
        // A control char makes HeaderValue::from_str fail; it is skipped, not
        // turned into an allow-all.
        let oauth = crate::config::OAuthConfig {
            allowed_cors_origins: vec![
                "https://ok.example.com".to_string(),
                "bad\norigin".to_string(),
            ],
            ..Default::default()
        };
        let origins = cors_allow_origins(Some(&oauth));
        assert_eq!(
            origins,
            vec![HeaderValue::from_static("https://ok.example.com")]
        );
    }

    #[tokio::test]
    async fn view_worker_spawned_only_when_enabled() {
        let temp = tempfile::tempdir().unwrap();
        let disabled =
            test_storage_with_config(temp.path(), isolated_config(temp.path().join("disabled")))
                .await;
        assert!(
            spawn_view_worker_task(disabled, CancellationToken::new())
                .unwrap()
                .is_none()
        );

        let mut config = isolated_config(temp.path().join("enabled"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.git.push_auth = Some(PushAuth::None);
        config.git.ssh_receive_pack = Some(false);
        config.cedar.enforcement = "off".to_owned();
        config.views.enabled = true;
        assert!(config.validate().is_ok());
        let storage = test_storage_with_config(temp.path(), config).await;
        let token = CancellationToken::new();
        let worker = spawn_view_worker_task(storage.clone(), token.clone())
            .unwrap()
            .unwrap();
        token.cancel();
        tokio::time::timeout(Duration::from_secs(5), worker)
            .await
            .unwrap()
            .unwrap();

        let started = Arc::new(AtomicUsize::new(0));
        let dropped = Arc::new(AtomicBool::new(false));
        let started_round = started.clone();
        let dropped_round = dropped.clone();
        let round: ViewWorkerRound = Arc::new(move |_| {
            let started = started_round.clone();
            let dropped = dropped_round.clone();
            Box::pin(async move {
                let _flag = RoundDropFlag(dropped);
                started.fetch_add(1, Ordering::SeqCst);
                std::future::pending::<Result<(), MegaError>>().await
            })
        });
        let token = CancellationToken::new();
        let worker = spawn_view_worker_with_round(storage, token.clone(), round)
            .unwrap()
            .unwrap();
        tokio::time::timeout(Duration::from_secs(2), async {
            while started.load(Ordering::SeqCst) == 0 {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap();
        token.cancel();
        tokio::time::timeout(Duration::from_secs(5), worker)
            .await
            .unwrap()
            .unwrap();
        assert!(dropped.load(Ordering::SeqCst));
    }
    use crate::config::{
        ArtifactGcConfig, BuckConfig, reload::ConfigHandle, testing::isolated_config,
    };

    #[test]
    fn buck_cleanup_subscriber_updates_control_from_reload() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("base"));
        config.buck = Some(BuckConfig {
            enable_session_cleanup: true,
            cleanup_interval: 300,
            completed_retention_days: 7,
            ..Default::default()
        });
        let mut candidate = config.clone();
        candidate.buck = Some(BuckConfig {
            enable_session_cleanup: false,
            cleanup_interval: 60,
            completed_retention_days: 1,
            ..Default::default()
        });
        let control = BuckCleanupTaskControl::new(BuckCleanupTaskConfig::from_config(&config));
        let handle = ConfigHandle::new(config);

        handle
            .subscribe(config_reload_buck_cleanup_subscriber(control.clone()))
            .expect("subscribe");
        let report = handle.reload(candidate).expect("reload should succeed");

        assert_eq!(
            report.applied_fields,
            vec![
                "buck.enable_session_cleanup",
                "buck.cleanup_interval",
                "buck.completed_retention_days"
            ]
        );
        assert_eq!(
            control.current(),
            BuckCleanupTaskConfig {
                enabled: false,
                cleanup_interval: 60,
                completed_retention_days: 1,
            }
        );
    }

    #[test]
    fn artifact_gc_subscriber_updates_control_from_reload() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("base"));
        config.artifacts_gc = ArtifactGcConfig {
            enable: true,
            interval_secs: 3600,
            grace_secs: 86_400,
            batch_limit: 100,
        };
        let mut candidate = config.clone();
        candidate.artifacts_gc = ArtifactGcConfig {
            enable: true,
            interval_secs: 120,
            grace_secs: 600,
            batch_limit: 10,
        };
        let control = ArtifactGcTaskControl::new(config.artifacts_gc.clone());
        let handle = ConfigHandle::new(config);

        handle
            .subscribe(config_reload_artifact_gc_subscriber(control.clone()))
            .expect("subscribe");
        let report = handle.reload(candidate).expect("reload should succeed");

        assert_eq!(
            report.applied_fields,
            vec![
                "artifacts_gc.interval_secs",
                "artifacts_gc.grace_secs",
                "artifacts_gc.batch_limit"
            ]
        );
        assert_eq!(
            control.current(),
            ArtifactGcConfig {
                enable: true,
                interval_secs: 120,
                grace_secs: 600,
                batch_limit: 10,
            }
        );
    }

    #[tokio::test]
    async fn k8s_readiness_terminate_select() {
        let token = CancellationToken::new();
        #[cfg(unix)]
        {
            use tokio::signal::unix::SignalKind;
            assert!(termination_signal(SignalKind::from_raw(-1)).is_err());
        }
        let fresh = CancellationToken::new();
        tokio::time::timeout(
            Duration::from_secs(1),
            service_shutdown(&fresh, std::future::ready(())),
        )
        .await
        .unwrap();
        assert!(!fresh.is_cancelled());
        let signal = service_shutdown(&token, std::future::pending());
        tokio::pin!(signal);
        assert!(futures::poll!(&mut signal).is_pending());
        token.cancel();
        tokio::time::timeout(Duration::from_secs(1), signal)
            .await
            .unwrap();
    }

    #[test]
    fn broadcast_shutdown_cancels_notification_tasks() {
        let shutdown_token = CancellationToken::new();
        let notification_shutdown = CancellationToken::new();

        broadcast_shutdown(&shutdown_token, &notification_shutdown);

        assert!(shutdown_token.is_cancelled());
        assert!(notification_shutdown.is_cancelled());
    }

    #[test]
    fn malformed_info_refs_query_returns_protocol_error() {
        let err =
            parse_info_refs_params("service=git-status").expect_err("bad service should fail");

        assert!(matches!(err, ProtocolError::InvalidInput(_)));
    }

    #[test]
    fn info_refs_query_rejects_extra_and_duplicate_parameters() {
        let extra = parse_info_refs_params("service=git-upload-pack&foo=bar")
            .expect_err("extra query parameter should fail");
        let duplicate = parse_info_refs_params("service=git-upload-pack&service=git-receive-pack")
            .expect_err("duplicate service parameter should fail");

        assert!(matches!(extra, ProtocolError::InvalidInput(_)));
        assert!(matches!(duplicate, ProtocolError::InvalidInput(_)));
    }

    #[test]
    fn test_rewrite_lfs_uri_basic() {
        let req = Request::builder()
            .uri("/repo/a/b/info/lfs/objects/123")
            .body(())
            .unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(new_req.uri().path(), "/info/lfs/objects/123");
    }

    #[test]
    fn lfs_rewrite_preserves_original_uri_for_disabled_traces_guard() {
        for path in [
            "/%2etraces/by-scope/example.git/info/lfs/objects/batch?x=1",
            "/.traces%2Fby-scope/example.git/info/lfs/objects/batch?x=1",
            "/project/control.git/info/lfs/objects/batch?x=1",
        ] {
            let req = Request::builder().uri(path).body("unread body").unwrap();
            let req = rewrite_lfs_request_uri(req);
            assert_eq!(req.uri(), "/info/lfs/objects/batch?x=1");
            assert_eq!(
                req.extensions()
                    .get::<crate::contract::git_protocol::http::OriginalGitHttpUri>()
                    .expect("original URI before rewrite")
                    .0,
                path
            );
            assert_eq!(req.body(), &"unread body");
        }
    }

    #[test]
    fn test_rewrite_keeps_query_string() {
        let req = Request::builder()
            .uri("/repo/a/info/lfs/locks?token=abc123")
            .body(())
            .unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(
            new_req.uri().path_and_query().unwrap().to_string(),
            "/info/lfs/locks?token=abc123"
        );
    }

    #[test]
    fn test_no_rewrite_when_no_lfs_prefix() {
        let req = Request::builder().uri("/not-lfs-path").body(()).unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(new_req.uri().path(), "/not-lfs-path");
    }

    #[test]
    fn test_rewrite_with_trailing_slash() {
        let req = Request::builder()
            .uri("/repo/info/lfs/locks/")
            .body(())
            .unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(new_req.uri().path(), "/info/lfs/locks/");
    }

    #[test]
    fn test_rewrite_complex_path() {
        let req = Request::builder()
            .uri("/a/b/c/info/lfs/objects/abc/def/ghi")
            .body(())
            .unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(new_req.uri().path(), "/info/lfs/objects/abc/def/ghi");
    }

    #[test]
    fn test_rewrite_when_repo_path_contains_info_lfs() {
        let req = Request::builder()
            .uri("/repos/info/lfs/info/lfs/objects/123")
            .body(())
            .unwrap();

        let new_req = rewrite_lfs_request_uri(req);

        assert_eq!(new_req.uri().path(), "/info/lfs/objects/123");
    }

    #[test]
    fn rewrite_media_path_keeps_repo_prefix_and_standard_lfs_shape() {
        let media = Request::builder()
            .uri("/acme/app.git/info/lfs/libra/media/v1/capabilities")
            .body(())
            .unwrap();
        let media = rewrite_lfs_request_uri(media);
        assert_eq!(media.uri().path(), "/info/lfs/libra/media/v1/capabilities");
        assert_eq!(
            media
                .extensions()
                .get::<crate::api::router::lfs_router::LfsRepoContext>()
                .map(|c| c.0.as_str()),
            Some("/acme/app.git")
        );

        let objects = Request::builder()
            .uri("/acme/app.git/info/lfs/objects/batch")
            .body(())
            .unwrap();
        let objects = rewrite_lfs_request_uri(objects);
        assert_eq!(objects.uri().path(), "/info/lfs/objects/batch");
        assert_eq!(
            objects
                .extensions()
                .get::<crate::api::router::lfs_router::LfsRepoContext>()
                .map(|c| c.0.as_str()),
            Some("/acme/app.git")
        );
    }

    #[test]
    fn push_auth_none_warns_that_pusher_identity_is_absent() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        use tracing_subscriber::fmt::MakeWriter;

        #[derive(Clone)]
        struct Buf(Arc<Mutex<Vec<u8>>>);
        impl Write for Buf {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        impl MakeWriter<'_> for Buf {
            type Writer = Buf;
            fn make_writer(&self) -> Self::Writer {
                self.clone()
            }
        }

        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut none = isolated_config(temp_dir.path().join("none"));
        none.git.push_auth = Some(PushAuth::None);
        let buf = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_writer(Buf(buf.clone()))
            .with_max_level(tracing::Level::WARN)
            .finish();
        tracing::subscriber::with_default(subscriber, || {
            warn_if_unauthenticated_push(&none);
        });
        let out = String::from_utf8(buf.lock().unwrap().clone()).expect("utf8");
        assert!(
            out.contains("git.push_auth=none") && out.contains("no pusher identity"),
            "missing identity warning: {out}"
        );
    }

    #[test]
    fn storage_only_skips_oauth_http_gate() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("base"));
        config.oauth = None;
        config.git.push_auth = Some(PushAuth::None);
        crate::config::validate::require_oauth_for_http_service(&config)
            .expect("storage-only HTTP must start without [oauth]");
    }

    #[test]
    fn omitted_push_auth_still_requires_oauth_http_gate() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut config = isolated_config(temp_dir.path().join("base"));
        config.oauth = None;
        let err = crate::config::validate::require_oauth_for_http_service(&config)
            .expect_err("omitted push_auth keeps the OAuth HTTP form");
        assert!(
            err.to_string().contains("[oauth]"),
            "unexpected error: {err}"
        );
    }

    fn assert_tags_list_is_get_only(api: &utoipa::openapi::OpenApi) {
        let item = api
            .paths
            .paths
            .iter()
            .find(|(k, _)| k.ends_with("/tags/list"))
            .map(|(_, v)| v)
            .expect("/tags/list");
        assert!(item.get.is_some(), "list must be GET");
        assert!(item.post.is_none(), "list must not be POST");
    }

    #[test]
    fn storage_only_openapi_includes_writes_omits_cl_auth_user() {
        let api = storage_only_openapi_doc(false, false, false);
        let paths: Vec<String> = api.paths.paths.keys().cloned().collect();
        assert!(
            paths.iter().any(|p| p.ends_with("/status")),
            "storage-only OpenAPI must include /status: {paths:?}"
        );
        assert!(
            paths
                .iter()
                .any(|p| p.contains("/blob") || p.contains("/tree")),
            "storage-only OpenAPI must include blob/tree reads: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("/lfs")),
            "storage-only OpenAPI must include LFS: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("create-entry")),
            "storage-only OpenAPI must include create-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("delete-entry")),
            "storage-only OpenAPI must include delete-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("move-entry")),
            "storage-only OpenAPI must include move-entry: {paths:?}"
        );
        for needle in ["/tags", "/tags/list", "/tags/{name}"] {
            assert!(
                paths.iter().any(|p| p.ends_with(needle)),
                "storage-only OpenAPI must include {needle} (LB-04): {paths:?}"
            );
        }
        for needle in [
            "/api/v1/repos/{repo}/artifacts/discovery",
            "/api/v1/repos/{repo}/artifacts/batch",
            "/api/v1/repos/{repo}/artifacts/commit",
            "/api/v1/repos/{repo}/artifacts/objects/{oid}",
        ] {
            assert!(
                paths.iter().any(|p| p == needle),
                "storage-only OpenAPI must include {needle} (AR-01): {paths:?}"
            );
        }
        assert_tags_list_is_get_only(&api);
        assert!(
            paths.iter().any(|p| p.contains("/edit/save")),
            "storage-only OpenAPI must include /edit/save: {paths:?}"
        );
        assert!(
            paths.iter().all(|p| !p.contains("/v2")),
            "storage-only OpenAPI without include_oci must omit /v2: {paths:?}"
        );
        for needle in ["/auth", "/cl", "/user"] {
            assert!(
                paths.iter().all(|p| !p.contains(needle)),
                "storage-only OpenAPI must not include {needle}: {paths:?}"
            );
        }
    }

    #[test]
    fn storage_only_openapi_include_oci_dual_state() {
        let with_oci = storage_only_openapi_doc(true, false, false);
        let with_paths: Vec<String> = with_oci.paths.paths.keys().cloned().collect();
        assert!(
            with_paths.iter().any(|p| p.contains("/v2")),
            "include_oci=true must document /v2: {with_paths:?}"
        );

        let without_oci = storage_only_openapi_doc(false, false, false);
        let without_paths: Vec<String> = without_oci.paths.paths.keys().cloned().collect();
        assert!(
            without_paths.iter().all(|p| !p.contains("/v2")),
            "include_oci=false must omit /v2: {without_paths:?}"
        );
    }

    #[test]
    fn openapi_omits_agent_capture_for_both_flags() {
        for include in [false, true] {
            let paths: Vec<String> = storage_only_openapi_doc(false, include, false)
                .paths
                .paths
                .keys()
                .cloned()
                .collect();
            assert!(
                paths.iter().all(|p| !p.contains("agent-capture")),
                "storage-only include={include} must omit the retired surface: {paths:?}"
            );
            let trunk: Vec<String> = trunk_openapi_doc(false, include, false)
                .paths
                .paths
                .keys()
                .cloned()
                .collect();
            assert!(
                trunk.iter().all(|p| !p.contains("agent-capture")),
                "trunk include={include} must omit the retired surface: {trunk:?}"
            );
        }
    }

    #[test]
    fn trunk_openapi_includes_writes_omits_cl_issue_reviewer() {
        let api = trunk_openapi_doc(false, false, false);
        let paths: Vec<String> = api.paths.paths.keys().cloned().collect();
        assert!(
            paths
                .iter()
                .any(|p| p.contains("/blob") || p.contains("/tree")),
            "trunk OpenAPI must keep readonly preview: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("/lfs")),
            "trunk OpenAPI must include LFS: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("create-entry")),
            "trunk OpenAPI must include create-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("delete-entry")),
            "trunk OpenAPI must include delete-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("move-entry")),
            "trunk OpenAPI must include move-entry: {paths:?}"
        );
        for needle in ["/tags", "/tags/list", "/tags/{name}"] {
            assert!(
                paths.iter().any(|p| p.ends_with(needle)),
                "trunk OpenAPI must include {needle} (LB-04): {paths:?}"
            );
        }
        for needle in [
            "/api/v1/repos/{repo}/artifacts/discovery",
            "/api/v1/repos/{repo}/artifacts/batch",
            "/api/v1/repos/{repo}/artifacts/commit",
            "/api/v1/repos/{repo}/artifacts/objects/{oid}",
        ] {
            assert!(
                paths.iter().any(|p| p == needle),
                "trunk OpenAPI must include {needle} (AR-01): {paths:?}"
            );
        }
        assert_tags_list_is_get_only(&api);
        assert!(
            paths.iter().any(|p| p.contains("/edit/save")),
            "trunk OpenAPI must include /edit/save: {paths:?}"
        );
        assert!(
            paths.iter().all(|p| !p.contains("/v2")),
            "trunk OpenAPI without include_oci must omit /v2: {paths:?}"
        );
        for needle in ["/cl", "/issue", "reviewer", "/user"] {
            assert!(
                paths.iter().all(|p| !p.contains(needle)),
                "trunk OpenAPI must not include {needle}: {paths:?}"
            );
        }
    }

    #[test]
    fn trunk_openapi_include_oci_dual_state() {
        let with_oci = trunk_openapi_doc(true, false, false);
        let with_paths: Vec<String> = with_oci.paths.paths.keys().cloned().collect();
        assert!(
            with_paths.iter().any(|p| p.contains("/v2")),
            "include_oci=true must document /v2: {with_paths:?}"
        );

        let without_oci = trunk_openapi_doc(false, false, false);
        let without_paths: Vec<String> = without_oci.paths.paths.keys().cloned().collect();
        assert!(
            without_paths.iter().all(|p| !p.contains("/v2")),
            "include_oci=false must omit /v2: {without_paths:?}"
        );
    }

    #[test]
    fn artifact_routes_are_independent_of_oci_in_both_profiles() {
        for profile in [
            "config/config-review.toml",
            "config/config-storage-only.toml",
        ] {
            let mut config = load_repo_config_for_openapi(profile);
            assert!(config.artifacts.enabled);
            for oci in [false, true] {
                config.oci.enabled = oci;
                config.artifacts.enabled = true;
                let enabled = build_openapi(&config).paths.paths;
                config.artifacts.enabled = false;
                let disabled = build_openapi(&config).paths.paths;
                assert!(enabled.contains_key("/api/v1/repos/{repo}/artifacts/discovery"));
                for path in enabled.keys() {
                    assert_eq!(
                        disabled.contains_key(path),
                        !path.contains("/artifacts/"),
                        "{path}"
                    );
                }
                assert_eq!(disabled.keys().any(|path| path.starts_with("/v2")), oci);
            }
        }
    }

    #[test]
    fn review_openapi_respects_oci_enabled() {
        let mut cfg = load_repo_config_for_openapi("config/config-review.toml");
        assert!(cfg.oci.enabled, "review config enables OCI by default");

        let with_paths: Vec<String> = build_openapi(&cfg).paths.paths.keys().cloned().collect();
        assert!(
            with_paths.iter().any(|p| p.starts_with("/v2")),
            "review OpenAPI with oci.enabled=true must include OCI /v2: {with_paths:?}"
        );

        cfg.oci.enabled = false;
        let without_paths: Vec<String> = build_openapi(&cfg).paths.paths.keys().cloned().collect();
        assert!(
            without_paths.iter().all(|p| !p.starts_with("/v2")),
            "review OpenAPI with oci.enabled=false must omit OCI /v2: {without_paths:?}"
        );
    }

    #[test]
    fn oauth_openapi_still_includes_cl_user_and_preview_writes() {
        let (_, api) = OpenApiRouter::with_openapi(ApiDoc::openapi())
            .nest("/api/v1", api_router::routers())
            .split_for_parts();
        let paths: Vec<String> = api.paths.paths.keys().cloned().collect();
        assert!(
            paths.iter().any(|p| p.contains("/cl")),
            "OAuth OpenAPI must include /cl: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("/user")),
            "OAuth OpenAPI must include /user: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("create-entry")),
            "OAuth OpenAPI must include create-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("delete-entry")),
            "OAuth OpenAPI must include delete-entry: {paths:?}"
        );
        assert!(
            paths.iter().any(|p| p.contains("move-entry")),
            "OAuth OpenAPI must include move-entry: {paths:?}"
        );
        for needle in ["/tags", "/tags/list", "/tags/{name}"] {
            assert!(
                paths.iter().any(|p| p.ends_with(needle)),
                "OAuth OpenAPI must include {needle} (LB-04): {paths:?}"
            );
        }
        assert_tags_list_is_get_only(&api);
    }

    #[tokio::test]
    async fn un02_first_build_off_is_noop() {
        let dir = tempfile::tempdir().unwrap();
        let storage = crate::jupiter::tests::test_storage(dir.path()).await;
        let shared = SharedEntityStore::new();
        ensure_authz_first_build(&shared, &storage, Enforcement::Off)
            .await
            .expect("off must be a no-op");
        assert!(shared.snapshot().is_none(), "off must not build");
    }

    #[tokio::test]
    async fn un02_first_build_failure_propagates() {
        let dir = tempfile::tempdir().unwrap();
        let storage = crate::jupiter::tests::test_storage(dir.path()).await;
        let shared = SharedEntityStore::new();
        // Empty test storage has no root repo -> first build fails, which must
        // fail server startup (UN-02 AC 6/7).
        let err = ensure_authz_first_build(&shared, &storage, Enforcement::Enforce)
            .await
            .expect_err("first build must fail without a root repo");
        assert!(
            err.to_string().contains("Root ref not found")
                || err.to_string().contains("first-build")
        );
    }

    #[tokio::test]
    async fn un02_first_build_shadow_failure_propagates() {
        let dir = tempfile::tempdir().unwrap();
        let storage = crate::jupiter::tests::test_storage(dir.path()).await;
        let shared = SharedEntityStore::new();
        // `shadow` also builds the store, so a failed first build must fail
        // server startup (UN-02 AC 6).
        let err = ensure_authz_first_build(&shared, &storage, Enforcement::Shadow)
            .await
            .expect_err("shadow first build must fail without a root repo");
        assert!(
            err.to_string().contains("Root ref not found")
                || err.to_string().contains("first-build")
        );
    }

    #[tokio::test]
    async fn oci_token_routes_follow_oci_and_oauth() {
        use std::collections::BTreeSet;

        use axum::{body::to_bytes, http::header::COOKIE, routing::get};
        use tokio::net::TcpListener;

        use crate::{
            config::{OAuthConfig, PushTokenConfig, testing::isolated_config},
            contract::api::common::CommonResult,
        };

        let temp = tempfile::tempdir().expect("temp dir");
        let base_storage_only = |name: &str| {
            let mut cfg = isolated_config(temp.path().join(name));
            cfg.monorepo.push_policy = PushPolicy::Trunk;
            cfg.git.push_auth = Some(PushAuth::Token);
            cfg.git.ssh_receive_pack = Some(false);
            cfg.git.push_tokens = vec![PushTokenConfig {
                name: "ci".to_owned(),
                token: "ocr02-static-secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }];
            cfg.oauth = None;
            cfg
        };

        // Start a real local mock website session server on 127.0.0.1:0.
        let mock_app = axum::Router::new().route(
            "/api/auth/get-session",
            get(|headers: http::HeaderMap| async move {
                let cookie = headers
                    .get(COOKIE)
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or_default();
                if cookie.contains("better-auth.session_token=valid-ocr02-session") {
                    (
                        StatusCode::OK,
                        r#"{"session":{"id":"sess-ocr02"},"user":{"id":"u-alice","name":"alice","email":"alice@example.test","image":null,"banned":false}}"#,
                    )
                } else {
                    (StatusCode::OK, "null")
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind mock website");
        let mock_addr = listener.local_addr().expect("local addr");
        let mock_server = tokio::spawn(async move {
            let _ = axum::serve(listener, mock_app).await;
        });
        let website_base = format!("http://{mock_addr}");
        let valid_oauth = || {
            Some(OAuthConfig {
                website_api_base_url: website_base.clone(),
                session_cookie_names: vec!["better-auth.session_token".to_owned()],
                ..OAuthConfig::default()
            })
        };

        // AC1: oci.accept_user_tokens=true with no [oauth] section -> no /api/v1/user/token prefix.
        let mut no_oauth = base_storage_only("no-oauth");
        no_oauth.oci.enabled = true;
        no_oauth.oci.accept_user_tokens = true;
        no_oauth.oauth = None;
        assert!(!mount_oci_user_tokens(&no_oauth));
        let (no_oauth_router, no_oauth_api) = OpenApiRouter::new()
            .nest("/api/v1", storage_only_api_v1(&no_oauth))
            .split_for_parts();
        assert!(
            no_oauth_api
                .paths
                .paths
                .keys()
                .all(|p| !p.starts_with("/api/v1/user/token")),
            "AC1: no [oauth] must not register /api/v1/user/token*"
        );
        let resp = no_oauth_router
            .with_state(dummy_api_state())
            .oneshot(
                Request::post("/api/v1/user/token/generate")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);

        // AC2: storage_only=true, oci.enabled=true, oci.accept_user_tokens=false -> no /api/v1/user/token prefix.
        let mut flag_off = base_storage_only("flag-off");
        flag_off.oci.enabled = true;
        flag_off.oci.accept_user_tokens = false;
        flag_off.oauth = valid_oauth();
        assert!(!mount_oci_user_tokens(&flag_off));
        let (flag_off_router, flag_off_api) = OpenApiRouter::new()
            .nest("/api/v1", storage_only_api_v1(&flag_off))
            .split_for_parts();
        assert!(
            flag_off_api
                .paths
                .paths
                .keys()
                .all(|p| !p.starts_with("/api/v1/user/token")),
            "AC2: accept_user_tokens=false must not register /api/v1/user/token*"
        );
        let resp = flag_off_router
            .with_state(dummy_api_state())
            .oneshot(
                Request::get("/api/v1/user/token/list")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(resp.status(), StatusCode::NOT_FOUND);

        // Enabled configuration: storage_only=true, oci.enabled=true, oci.accept_user_tokens=true, non-empty website_api_base_url.
        let mut enabled = base_storage_only("enabled");
        enabled.oci.enabled = true;
        enabled.oci.accept_user_tokens = true;
        enabled.oauth = valid_oauth();
        assert!(mount_oci_user_tokens(&enabled));
        let (enabled_session_store, _) =
            resolve_session_store_and_origins(&enabled).expect("enabled session store");
        assert!(
            matches!(enabled_session_store, BrowserSessionStore::Website(_)),
            "enabled storage-only OCI with website base URL must use WebsiteSessionStore"
        );

        let (enabled_router, enabled_api) = OpenApiRouter::new()
            .nest("/api/v1", storage_only_api_v1(&enabled))
            .split_for_parts();

        // AC6: added path set vs baseline storage-only equals exactly the 3 token routes.
        let baseline_paths: BTreeSet<String> = flag_off_api.paths.paths.keys().cloned().collect();
        let enabled_paths: BTreeSet<String> = enabled_api.paths.paths.keys().cloned().collect();
        let added: BTreeSet<String> = enabled_paths.difference(&baseline_paths).cloned().collect();
        let removed: BTreeSet<String> =
            baseline_paths.difference(&enabled_paths).cloned().collect();
        let expected_added: BTreeSet<String> = [
            "/api/v1/user/token/generate".to_owned(),
            "/api/v1/user/token/list".to_owned(),
            "/api/v1/user/token/{key_id}".to_owned(),
        ]
        .into_iter()
        .collect();
        assert_eq!(added, expected_added, "AC6: exact 3 token paths added");
        assert!(removed.is_empty(), "AC6: no baseline paths removed");

        // Build live router backed by real test Postgres + WebsiteSessionStore.
        let storage = test_storage_with_config(temp.path(), enabled.clone()).await;
        let mut state = dummy_api_state();
        state.storage = storage.clone();
        state.session_store = enabled_session_store;
        let app = enabled_router.with_state(state);

        // Verify SSH, notifications, and GET /api/v1/user are NOT mounted.
        for absent in [
            ("GET", "/api/v1/user"),
            ("POST", "/api/v1/user/ssh"),
            ("GET", "/api/v1/user/notifications/preferences"),
        ] {
            let resp = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(absent.0)
                        .uri(absent.1)
                        .body(Body::empty())
                        .expect("request"),
                )
                .await
                .expect("response");
            assert_eq!(resp.status(), StatusCode::NOT_FOUND, "absent: {absent:?}");
        }

        // AC5: no cookie on POST /api/v1/user/token/generate returns 401.
        let unauth_resp = app
            .clone()
            .oneshot(
                Request::post("/api/v1/user/token/generate")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("unauth response");
        assert_eq!(unauth_resp.status(), StatusCode::UNAUTHORIZED);
        assert!(
            storage
                .user_storage()
                .list_token("alice".to_owned())
                .await
                .expect("list before")
                .is_empty()
        );

        // AC3: website session cookie on POST /api/v1/user/token/generate inserts a row into access_token.
        let gen_resp = app
            .clone()
            .oneshot(
                Request::post("/api/v1/user/token/generate")
                    .header(COOKIE, "better-auth.session_token=valid-ocr02-session")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("generate response");
        assert_eq!(gen_resp.status(), StatusCode::OK);
        let gen_body = to_bytes(gen_resp.into_body(), usize::MAX)
            .await
            .expect("body");
        let parsed: CommonResult<String> =
            serde_json::from_slice(&gen_body).expect("parse generate response");
        let generated_token = parsed.data.expect("generated token string");
        let rows = storage
            .user_storage()
            .list_token("alice".to_owned())
            .await
            .expect("list after generate");
        assert_eq!(
            rows.len(),
            1,
            "AC3: generate must insert one access_token row"
        );
        assert_eq!(rows[0].token, generated_token);
        let key_id = rows[0].id;

        // AC4: DELETE /api/v1/user/token/{key_id} removes the access_token row.
        let del_resp = app
            .clone()
            .oneshot(
                Request::delete(format!("/api/v1/user/token/{key_id}"))
                    .header(COOKIE, "better-auth.session_token=valid-ocr02-session")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("delete response");
        assert_eq!(del_resp.status(), StatusCode::OK);
        let rows_after_delete = storage
            .user_storage()
            .list_token("alice".to_owned())
            .await
            .expect("list after delete");
        assert!(
            rows_after_delete.is_empty(),
            "AC4: delete must remove the access_token row"
        );

        // AC7: review mode (git.storage_only()==false) still registers /api/v1/user/ssh and uses WebsiteSessionStore.
        let mut review_cfg = isolated_config(temp.path().join("review"));
        review_cfg.monorepo.push_policy = PushPolicy::Review;
        review_cfg.git.push_auth = None;
        review_cfg.oauth = valid_oauth();
        assert!(!review_cfg.git.storage_only());
        let (review_store, _) =
            resolve_session_store_and_origins(&review_cfg).expect("review session store");
        assert!(matches!(review_store, BrowserSessionStore::Website(_)));
        let review_api = OpenApiRouter::new()
            .nest("/api/v1", api_router::routers())
            .split_for_parts()
            .1;
        assert!(
            review_api.paths.paths.contains_key("/api/v1/user/ssh"),
            "AC7: review mode must keep /api/v1/user/ssh"
        );

        // AC8: all storage-only configurations other than (oci.enabled && oci.accept_user_tokens && non-empty website URL)
        // keep BrowserSessionStore::Anonymous.
        let mut oci_disabled = base_storage_only("oci-disabled");
        oci_disabled.oci.enabled = false;
        oci_disabled.oci.accept_user_tokens = true;
        oci_disabled.oauth = valid_oauth();

        let mut blank_url = base_storage_only("blank-url");
        blank_url.oci.enabled = true;
        blank_url.oci.accept_user_tokens = true;
        blank_url.oauth = Some(OAuthConfig {
            website_api_base_url: "   ".to_owned(),
            ..OAuthConfig::default()
        });

        let default_storage_only = base_storage_only("default-storage-only");

        for (label, cfg) in [
            ("default storage-only", &default_storage_only),
            ("accept_user_tokens=false with oauth", &flag_off),
            ("no oauth section", &no_oauth),
            (
                "oci.enabled=false with accept_user_tokens=true",
                &oci_disabled,
            ),
            ("whitespace website_api_base_url", &blank_url),
        ] {
            assert!(!mount_oci_user_tokens(cfg), "AC8: {label}");
            let (store, _) =
                resolve_session_store_and_origins(cfg).expect("anonymous session store");
            assert!(
                matches!(store, BrowserSessionStore::Anonymous),
                "AC8: {label} must keep BrowserSessionStore::Anonymous"
            );
        }

        mock_server.abort();
    }

    // ------------------------------------------------------------------
    // BRH-10: OpenAPI route absence, write classification & trunk snapshot
    // ------------------------------------------------------------------

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    enum ReviewWriteAuthClass {
        Actor,
        Admin,
        CiHmac,
        Retired410,
        ReadViaPost,
        LfsToken,
        LfsGrant,
    }

    /// Supplementary non-OpenAPI review write surfaces tracked alongside the
    /// OpenAPI classification inventory (MST/2 and `fastcdc` media runtime
    /// anonymous 401 probes live in BRH-33; Git smart HTTP is out of scope).
    const NON_OPENAPI_REVIEW_WRITE_SURFACES: &[(&str, &str)] = &[
        (
            "/info/lfs/*",
            "LFS alias mirroring /api/v1/lfs/* (lfs-token / lfs-grant)",
        ),
        (
            "/api/v1/file/*",
            "raw read-only file preview surface (no writes)",
        ),
        (
            "POST /api/v2/snapshots/resolve",
            "MST/2 bearer token write (BRH-21 / BRH-33)",
        ),
        (
            "POST /api/v2/snapshots/leases/{lease_id}/renew",
            "MST/2 bearer token write (BRH-21 / BRH-33)",
        ),
        (
            "DELETE /api/v2/snapshots/leases/{lease_id}",
            "MST/2 bearer token write (BRH-21 / BRH-33)",
        ),
        (
            "POST /*/git-receive-pack",
            "Git smart HTTP push (authenticated via Git protocol layer)",
        ),
    ];

    fn load_repo_config_for_openapi(rel_path: &str) -> Config {
        let _env_lock = crate::config::testing::env_lock();
        let full_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(rel_path);
        let raw = std::fs::read_to_string(&full_path)
            .unwrap_or_else(|e| panic!("failed to read {}: {e}", full_path.display()));
        let temp = tempfile::tempdir().expect("tempdir for dummy push token");
        let token_path = temp.path().join("mega2-push-token");
        std::fs::write(&token_path, "brh10-snapshot-test-token").expect("write dummy token");
        let patched = raw.replace(
            "${file:/run/secrets/mega2-push-token}",
            &format!("${{file:{}}}", token_path.display()),
        );
        Config::load_str(&patched)
            .unwrap_or_else(|e| panic!("failed to load {rel_path} via Config::load_str: {e}"))
    }

    fn collect_openapi_routes(doc: &utoipa::openapi::OpenApi) -> Vec<(String, String)> {
        let mut routes = Vec::new();
        for (path, item) in &doc.paths.paths {
            let methods: [(&str, bool); 8] = [
                ("DELETE", item.delete.is_some()),
                ("GET", item.get.is_some()),
                ("HEAD", item.head.is_some()),
                ("OPTIONS", item.options.is_some()),
                ("PATCH", item.patch.is_some()),
                ("POST", item.post.is_some()),
                ("PUT", item.put.is_some()),
                ("TRACE", item.trace.is_some()),
            ];
            for (method, present) in methods {
                if present {
                    routes.push((method.to_owned(), path.clone()));
                }
            }
        }
        routes.sort();
        routes
    }

    fn collect_openapi_write_routes(
        doc: &utoipa::openapi::OpenApi,
    ) -> std::collections::BTreeSet<(String, String)> {
        collect_openapi_routes(doc)
            .into_iter()
            .filter(|(method, _)| matches!(method.as_str(), "POST" | "PUT" | "DELETE" | "PATCH"))
            .collect()
    }

    fn expected_review_write_classifications()
    -> std::collections::BTreeMap<(String, String), ReviewWriteAuthClass> {
        use ReviewWriteAuthClass::*;

        #[allow(unused_mut)]
        let mut entries: Vec<(&str, &str, ReviewWriteAuthClass)> = vec![
            // Admin-only write / admin-gated list endpoints
            ("POST", "/api/v1/admin/cedar/bootstrap-root-admin", Admin),
            ("PUT", "/api/v1/admin/cedar", Admin),
            ("POST", "/api/v1/admin/cedar/root-admins", Admin),
            (
                "DELETE",
                "/api/v1/admin/cedar/root-admins/{username}",
                Admin,
            ),
            ("PUT", "/api/v1/admin/cedar/groups/{name}", Admin),
            ("DELETE", "/api/v1/admin/cedar/groups/{name}", Admin),
            ("PUT", "/api/v1/admin/cedar/repos", Admin),
            ("DELETE", "/api/v1/admin/cedar/repos", Admin),
            (
                "DELETE",
                "/api/v1/admin/users/{username}/tokens/{id}",
                Admin,
            ),
            ("DELETE", "/api/v1/admin/users/{username}/ssh/{id}", Admin),
            (
                "POST",
                "/api/v1/admin/users/{username}/credentials/revoke-all",
                Admin,
            ),
            ("DELETE", "/api/v1/webhooks/{id}", Admin),
            ("POST", "/api/v1/push-queue/cancel/{id}", Admin),
            ("POST", "/api/v1/push-queue/clear-hard-stop", Admin),
            ("POST", "/api/v1/push-queue/pause", Admin),
            ("POST", "/api/v1/push-queue/resume", Admin),
            ("POST", "/api/v1/repo/clone", Admin),
            ("POST", "/api/v1/webhooks", Admin),
            (
                "PUT",
                "/api/v1/admin/notification-event-types/{code}",
                Admin,
            ),
            ("PUT", "/api/v1/commits/{sha}/binding", Admin),
            // Authenticated actor write endpoints (LoginUser / WriteActor / MaybeWriteActor)
            ("DELETE", "/api/v1/gpg/remove", Actor),
            ("DELETE", "/api/v1/tags/{name}", Actor),
            ("DELETE", "/api/v1/user/ssh/{key_id}", Actor),
            ("DELETE", "/api/v1/user/token/{key_id}", Actor),
            ("POST", "/api/v1/buck/session/start", Actor),
            ("POST", "/api/v1/buck/session/{cl_link}/complete", Actor),
            ("POST", "/api/v1/buck/session/{cl_link}/file", Actor),
            ("POST", "/api/v1/buck/session/{cl_link}/manifest", Actor),
            ("POST", "/api/v1/cl/{link}/close", Actor),
            ("POST", "/api/v1/cl/{link}/comment", Actor),
            ("POST", "/api/v1/cl/{link}/merge", Actor),
            ("POST", "/api/v1/cl/{link}/reopen", Actor),
            ("POST", "/api/v1/cl/{link}/status", Actor),
            ("POST", "/api/v1/cl/{link}/title", Actor),
            ("POST", "/api/v1/cl/{link}/update-branch", Actor),
            ("POST", "/api/v1/create-entry", Actor),
            ("POST", "/api/v1/delete-entry", Actor),
            ("POST", "/api/v1/edit/save", Actor),
            ("POST", "/api/v1/gpg/add", Actor),
            ("POST", "/api/v1/merge-queue/add", Actor),
            ("POST", "/api/v1/merge-queue/retry/{cl_link}", Actor),
            ("POST", "/api/v1/move-entry", Actor),
            ("POST", "/api/v1/repos/{repo}/artifacts/batch", Actor),
            ("POST", "/api/v1/repos/{repo}/artifacts/commit", Actor),
            ("POST", "/api/v1/tags", Actor),
            ("POST", "/api/v1/user/ssh", Actor),
            ("POST", "/api/v1/user/token/generate", Actor),
            ("PUT", "/api/v1/repos/{repo}/artifacts/objects/{oid}", Actor),
            ("PUT", "/api/v1/user/notification/preferences", Actor),
            (
                "PUT",
                "/api/v1/user/notification/preferences/{event_type_code}",
                Actor,
            ),
            // Orion CI HMAC-signed callback
            ("PUT", "/api/v1/cl/{link}/checks/ci", CiHmac),
            // Permanently retired 410 Gone endpoints
            ("DELETE", "/api/v1/merge-queue/remove/{cl_link}", Retired410),
            ("POST", "/api/v1/merge-queue/cancel-all", Retired410),
            // Read-only POST queries
            ("POST", "/api/v1/cl/list", ReadViaPost),
            ("POST", "/api/v1/cl/{link}/files-changed", ReadViaPost),
            ("POST", "/api/v1/commits/history", ReadViaPost),
            ("POST", "/api/v1/commits/{sha}/files-changed", ReadViaPost),
            ("POST", "/api/v1/edit/diff-preview", ReadViaPost),
            // Review LFS PAT-authenticated operations (upload batch and lock
            // mutations always require PAT; read-only `locks/verify` and
            // `batch` download use `LfsAccess::Read` and follow
            // `git.anonymous_access`, BRH-20).
            ("POST", "/api/v1/lfs/locks", LfsToken),
            ("POST", "/api/v1/lfs/locks/verify", LfsToken),
            ("POST", "/api/v1/lfs/locks/{id}/unlock", LfsToken),
            ("POST", "/api/v1/lfs/objects/batch", LfsToken),
            // Review LFS batch-issued grant-authenticated PUT
            ("PUT", "/api/v1/lfs/objects/{object_id}", LfsGrant),
        ];

        #[cfg(feature = "fastcdc")]
        entries.extend([
            ("POST", "/api/v1/lfs/libra/media/v1/manifests", LfsToken),
            (
                "PUT",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/{page_no}",
                LfsToken,
            ),
            (
                "POST",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal",
                LfsToken,
            ),
            (
                "PUT",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}",
                LfsToken,
            ),
            (
                "POST",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize",
                LfsToken,
            ),
        ]);

        let mut map = std::collections::BTreeMap::new();
        for (method, path, class) in entries {
            let prev = map.insert((method.to_owned(), path.to_owned()), class);
            assert!(
                prev.is_none(),
                "duplicate write classification entry for {method} {path}"
            );
        }
        map
    }

    fn assert_review_write_classifications(doc: &utoipa::openapi::OpenApi) {
        let actual = collect_openapi_write_routes(doc);
        let expected = expected_review_write_classifications();
        let expected_keys: std::collections::BTreeSet<(String, String)> =
            expected.keys().cloned().collect();

        let unclassified: Vec<String> = actual
            .difference(&expected_keys)
            .map(|(m, p)| format!("{m} {p}"))
            .collect();
        let stale: Vec<String> = expected_keys
            .difference(&actual)
            .map(|(m, p)| format!("{m} {p}"))
            .collect();

        assert!(
            unclassified.is_empty() && stale.is_empty(),
            "review OpenAPI write classification mismatch!\nunclassified routes: {unclassified:?}\nstale table entries: {stale:?}"
        );
    }

    #[test]
    fn bot_routes_absent_from_review_openapi() {
        for rel_path in [
            "config/config-review.toml",
            "config/config-storage-only.toml",
        ] {
            let cfg = load_repo_config_for_openapi(rel_path);
            let doc = build_openapi(&cfg);
            let bot_paths: Vec<&String> = doc
                .paths
                .paths
                .keys()
                .filter(|path| path.contains("/bots"))
                .collect();
            assert!(
                bot_paths.is_empty(),
                "{rel_path} OpenAPI must not contain /bots routes, found: {bot_paths:?}"
            );
        }
    }

    #[test]
    fn anonymous_merge_route_absent_from_review_openapi() {
        for rel_path in [
            "config/config-review.toml",
            "config/config-storage-only.toml",
        ] {
            let cfg = load_repo_config_for_openapi(rel_path);
            let doc = build_openapi(&cfg);
            let anonymous_merge_paths: Vec<&String> = doc
                .paths
                .paths
                .keys()
                .filter(|path| path.contains("merge-no-auth"))
                .collect();
            assert!(
                anonymous_merge_paths.is_empty(),
                "{rel_path} OpenAPI must not contain merge-no-auth routes, found: {anonymous_merge_paths:?}"
            );
        }
    }

    #[test]
    fn review_write_operations_are_classified() {
        let cfg = load_repo_config_for_openapi("config/config-review.toml");
        assert_eq!(cfg.monorepo.push_policy, PushPolicy::Review);
        let doc = build_openapi(&cfg);
        assert_review_write_classifications(&doc);
        assert_eq!(
            NON_OPENAPI_REVIEW_WRITE_SURFACES.len(),
            6,
            "supplementary non-OpenAPI review surface inventory must track all 6 entries"
        );
    }

    #[cfg(feature = "fastcdc")]
    #[test]
    fn review_fastcdc_write_operations_are_classified() {
        let cfg = load_repo_config_for_openapi("config/config-review.toml");
        assert_eq!(cfg.monorepo.push_policy, PushPolicy::Review);
        let doc = build_openapi(&cfg);
        assert_review_write_classifications(&doc);

        let expected = expected_review_write_classifications();
        let actual = collect_openapi_write_routes(&doc);
        let media_writes = [
            ("POST", "/api/v1/lfs/libra/media/v1/manifests"),
            (
                "PUT",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/{page_no}",
            ),
            (
                "POST",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal",
            ),
            (
                "PUT",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}",
            ),
            (
                "POST",
                "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize",
            ),
        ];
        for (method, path) in media_writes {
            let key = (method.to_owned(), path.to_owned());
            assert!(
                actual.contains(&key),
                "fastcdc review OpenAPI must contain {method} {path}"
            );
            assert_eq!(
                expected.get(&key),
                Some(&ReviewWriteAuthClass::LfsToken),
                "fastcdc media write {method} {path} must be classified as lfs-token"
            );
        }
    }

    #[test]
    fn storage_only_route_snapshot() {
        let cfg = load_repo_config_for_openapi("config/config-storage-only.toml");
        assert!(cfg.git.storage_only());
        assert!(cfg.oci.enabled);
        assert!(!cfg.views.enabled);
        assert!(!cfg.traces.enabled);

        let doc = build_openapi(&cfg);
        let all_routes = collect_openapi_routes(&doc);
        let extra_methods: Vec<String> = all_routes
            .iter()
            .filter(|(m, _)| !matches!(m.as_str(), "GET" | "POST" | "PUT" | "PATCH" | "DELETE"))
            .map(|(m, p)| format!("{m} {p}"))
            .collect();
        assert_eq!(
            extra_methods,
            vec!["HEAD /api/v1/repos/{repo}/artifacts/objects/{oid}"],
            "unexpected non-CRUD OpenAPI operations in storage-only snapshot"
        );

        let actual: Vec<String> = all_routes
            .into_iter()
            .filter(|(m, _)| matches!(m.as_str(), "GET" | "POST" | "PUT" | "PATCH" | "DELETE"))
            .map(|(m, p)| format!("{m} {p}"))
            .collect();

        #[allow(unused_mut)]
        let mut expected: Vec<String> = [
            "DELETE /api/v1/tags/{name}",
            "GET /api/v1/blame",
            "GET /api/v1/blob",
            "GET /api/v1/github-sync/bindings/{id}/status",
            "GET /api/v1/latest-commit",
            "GET /api/v1/lfs/locks",
            "GET /api/v1/lfs/objects/{object_id}",
            "GET /api/v1/repos/{repo}/artifacts/discovery",
            "GET /api/v1/repos/{repo}/artifacts/objects/{oid}",
            "GET /api/v1/repos/{repo}/artifacts/resolve-file",
            "GET /api/v1/repos/{repo}/artifacts/sets",
            "GET /api/v1/repos/{repo}/artifacts/sets/{artifact_set_id}",
            "GET /api/v1/status",
            "GET /api/v1/tags/list",
            "GET /api/v1/tags/{name}",
            "GET /api/v1/tree",
            "GET /api/v1/tree/commit-info",
            "GET /api/v1/tree/content-hash",
            "GET /api/v1/tree/dir-hash",
            "GET /api/v1/tree/path-can-clone",
            "GET /v2/",
            "GET /v2/_catalog",
            "GET /v2/{name}/tags/list",
            "POST /api/v1/create-entry",
            "POST /api/v1/delete-entry",
            "POST /api/v1/edit/save",
            "POST /api/v1/github-sync/bindings/{id}/abort",
            "POST /api/v1/github-sync/bindings/{id}/cursor-reset",
            "POST /api/v1/github-sync/bindings/{id}/force",
            "POST /api/v1/import-repo/remove",
            "POST /api/v1/lfs/locks",
            "POST /api/v1/lfs/locks/verify",
            "POST /api/v1/lfs/locks/{id}/unlock",
            "POST /api/v1/lfs/objects/batch",
            "POST /api/v1/move-entry",
            "POST /api/v1/path/provision",
            "POST /api/v1/repos/{repo}/artifacts/batch",
            "POST /api/v1/repos/{repo}/artifacts/commit",
            "POST /api/v1/tags",
            "PUT /api/v1/lfs/objects/{object_id}",
            "PUT /api/v1/repos/{repo}/artifacts/objects/{oid}",
        ]
        .into_iter()
        .map(str::to_owned)
        .collect();

        #[cfg(feature = "fastcdc")]
        expected.extend(
            [
                "GET /api/v1/lfs/libra/media/v1/capabilities",
                "GET /api/v1/lfs/libra/media/v1/finalized/{manifest_id}",
                "GET /api/v1/lfs/libra/media/v1/finalized/{manifest_id}/chunks/{chunk_hash}",
                "GET /api/v1/lfs/libra/media/v1/finalized/{manifest_id}/pages",
                "GET /api/v1/lfs/libra/media/v1/manifests/by-media/{oid}",
                "GET /api/v1/lfs/libra/media/v1/manifests/by-media/{oid}/chunks/{chunk_hash}",
                "GET /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/missing",
                "GET /api/v1/lfs/libra/media/v1/tasks/{task_id}",
                "POST /api/v1/lfs/libra/media/v1/manifests",
                "POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize",
                "POST /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal",
                "PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}",
                "PUT /api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/{page_no}",
            ]
            .into_iter()
            .map(str::to_owned),
        );

        expected.sort();
        assert_eq!(
            actual, expected,
            "storage-only OpenAPI route set must match the BRH-01 baseline plus origin/main github-sync routes"
        );

        #[cfg(not(feature = "fastcdc"))]
        {
            use sha2::{Digest, Sha256};

            // Excluding the 4 post-BRH-01 `github-sync` operator routes added
            // on origin/main (OX-15..18), the core 37-route BRH-01 baseline
            // digest must stay byte-identical.
            let core_routes: Vec<&str> = actual
                .iter()
                .map(String::as_str)
                .filter(|r| !r.contains("/api/v1/github-sync/"))
                .collect();
            let joined = format!("{}\n", core_routes.join("\n"));
            let digest = hex::encode(Sha256::digest(joined.as_bytes()));
            assert_eq!(
                digest, "f8c9e0b872b711d6513699360cf390171283c366e95d75a5beb691267d7d1d60",
                "storage-only core 37-route OpenAPI baseline SHA-256 must match BRH-01"
            );
        }
    }

    // ------------------------------------------------------------------
    // BRH-33: MST/2 & fastcdc media endpoint-by-endpoint anonymous 401 guards
    // ------------------------------------------------------------------

    async fn review_guard_app() -> (tempfile::TempDir, Router) {
        use tokio_util::sync::CancellationToken;

        use crate::{
            config::{OAuthConfig, reload::ConfigHandle},
            contract::vault::integration::vault_core::VaultCore,
            jupiter::{
                service::{lfs_service::LfsService, storage_event_emitter::StorageEventEmitter},
                storage::object_storage::mock_object_storage,
                tests::test_storage_with_config,
            },
        };

        let temp = tempfile::tempdir().expect("tempdir for review_guard_app");
        let mut config = Config::mock();
        config.monorepo.push_policy = PushPolicy::Review;
        config.git.anonymous_access = true;
        config.oauth = Some(OAuthConfig {
            website_api_base_url: "http://127.0.0.1:3000".to_owned(),
            ..OAuthConfig::default()
        });
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_owned());
        config.mst2.auth_token = Some(crate::config::secret::SecretString::new(
            "brh33-review-mst2-token",
        ));

        let mut storage = test_storage_with_config(temp.path(), config.clone()).await;
        storage.lfs_service = LfsService {
            lfs_storage: storage.lfs_db_storage(),
            obj_storage: mock_object_storage(),
            storage_event_emitter: StorageEventEmitter::disabled(),
        };

        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned());
        let connection = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(redis_url).expect("open redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("lazy connection manager");
        let vault = VaultCore::config(storage.vault_storage(), temp.path().join("vault.key"))
            .await
            .expect("init test vault");
        let entity_store = Arc::new(SharedEntityStore::new());
        let config_arc = Arc::new(config.clone());
        let config_handle = ConfigHandle::new(config);
        let ctx = AppContext {
            storage,
            vault,
            config: config_arc,
            config_handle,
            connection,
            notification_shutdown: CancellationToken::new(),
            service_shutdown: CancellationToken::new(),
            entity_store,
            github_sync_worker: None,
        };
        let router = super::app(ctx, "127.0.0.1".to_owned(), 0)
            .await
            .expect("build review http_server::app");
        (temp, router)
    }

    #[tokio::test]
    async fn k8s_readiness_no_session_layer() -> anyhow::Result<()> {
        let (_temp, app) = review_guard_app().await;
        for (path, expected) in [
            ("/healthz", StatusCode::OK),
            ("/api/v1/user/token/list", StatusCode::UNAUTHORIZED),
        ] {
            let request = Request::get(path)
                .header(http::header::ORIGIN, "http://localhost")
                .header(http::header::COOKIE, "id=stale")
                .body(Body::empty())?;
            let response = app.clone().oneshot(request).await?;
            assert_eq!(response.status(), expected);
            assert_eq!(
                response.headers()[http::header::ACCESS_CONTROL_ALLOW_ORIGIN],
                "http://localhost"
            );
            assert!(!response.headers().contains_key(http::header::SET_COOKIE));
        }
        Ok(())
    }

    #[tokio::test]
    async fn review_mst2_resolve_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let resp = app
            .oneshot(
                Request::post("/api/v2/snapshots/resolve")
                    .header(http::header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        r#"{"target":{"kind":"latest"},"scope":"/","lease_seconds":600}"#,
                    ))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous POST /api/v2/snapshots/resolve must return 401 in review mode"
        );
    }

    #[tokio::test]
    async fn review_mst2_lease_renew_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let resp = app
            .oneshot(
                Request::post("/api/v2/snapshots/leases/lease-brh33-probe/renew")
                    .header(http::header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"lease_seconds":600}"#))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous POST /api/v2/snapshots/leases/{{lease_id}}/renew must return 401 in review mode"
        );
    }

    #[tokio::test]
    async fn review_mst2_lease_release_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let resp = app
            .oneshot(
                Request::delete("/api/v2/snapshots/leases/lease-brh33-probe")
                    .body(Body::empty())
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous DELETE /api/v2/snapshots/leases/{{lease_id}} must return 401 in review mode"
        );
    }

    #[cfg(feature = "fastcdc")]
    fn sample_media_manifest_and_page() -> (String, String, String, String, Vec<u8>) {
        use sha2::{Digest, Sha256};

        use crate::ceres::lfs::media::protocol::{
            COMPRESSION_NONE, ChunkEntry, CreatedBy, HASH_ALGORITHM, MANIFEST_VERSION,
            ManifestPage, MediaManifest,
        };

        let chunk_bytes = b"brh33-anonymous-guard-chunk-payload".to_vec();
        let chunk_hash = hex::encode(Sha256::digest(&chunk_bytes));
        let manifest = MediaManifest {
            version: MANIFEST_VERSION,
            algorithm: "fastcdc-v2020-32k".to_owned(),
            hash_algorithm: HASH_ALGORITHM.to_owned(),
            media_oid: chunk_hash.clone(),
            media_size: chunk_bytes.len() as u64,
            chunks: vec![ChunkEntry {
                offset: 0,
                length: chunk_bytes.len() as u64,
                chunk_hash: chunk_hash.clone(),
                encoded_length: chunk_bytes.len() as u64,
                compression: COMPRESSION_NONE.to_owned(),
                checksum: None,
            }],
            created_by: CreatedBy {
                client: "libra".to_owned(),
                version: "0.1.0".to_owned(),
                capabilities: vec!["fastcdc".to_owned()],
            },
            fallback_oid: None,
        };
        let manifest_json = serde_json::to_string(&manifest).expect("serialize MediaManifest");
        let parsed = MediaManifest::from_json(&manifest_json).expect("valid MediaManifest JSON");
        let manifest_id = parsed.id().expect("canonical manifest_id");
        let page = ManifestPage {
            page_no: 0,
            entries: parsed.chunks,
        };
        let page_json = serde_json::to_string(&page).expect("serialize ManifestPage");
        ManifestPage::from_json(&page_json).expect("valid ManifestPage JSON");
        (
            manifest_json,
            page_json,
            manifest_id,
            chunk_hash,
            chunk_bytes,
        )
    }

    #[cfg(feature = "fastcdc")]
    #[tokio::test]
    async fn review_media_prepare_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let (manifest_json, _, _, _, _) = sample_media_manifest_and_page();
        let resp = app
            .oneshot(
                Request::post("/api/v1/lfs/libra/media/v1/manifests")
                    .header(http::header::CONTENT_TYPE, "application/json")
                    .body(Body::from(manifest_json))
                    .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous POST /api/v1/lfs/libra/media/v1/manifests must return 401"
        );
    }

    #[cfg(feature = "fastcdc")]
    #[tokio::test]
    async fn review_media_put_page_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let (_, page_json, manifest_id, _, _) = sample_media_manifest_and_page();
        let resp = app
            .oneshot(
                Request::put(format!(
                    "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/pages/0"
                ))
                .header(http::header::CONTENT_TYPE, "application/json")
                .body(Body::from(page_json))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous PUT /api/v1/lfs/libra/media/v1/manifests/{{manifest_id}}/pages/{{page_no}} must return 401"
        );
    }

    #[cfg(feature = "fastcdc")]
    #[tokio::test]
    async fn review_media_seal_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let (_, _, manifest_id, _, _) = sample_media_manifest_and_page();
        let resp = app
            .oneshot(
                Request::post(format!(
                    "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/seal"
                ))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous POST /api/v1/lfs/libra/media/v1/manifests/{{manifest_id}}/seal must return 401"
        );
    }

    #[cfg(feature = "fastcdc")]
    #[tokio::test]
    async fn review_media_upload_chunk_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let (_, _, manifest_id, chunk_hash, chunk_bytes) = sample_media_manifest_and_page();
        let resp = app
            .oneshot(
                Request::put(format!(
                    "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/chunks/{chunk_hash}"
                ))
                .header(http::header::CONTENT_TYPE, "application/octet-stream")
                .body(Body::from(chunk_bytes))
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous PUT /api/v1/lfs/libra/media/v1/manifests/{{manifest_id}}/chunks/{{chunk_hash}} must return 401"
        );
    }

    #[cfg(feature = "fastcdc")]
    #[tokio::test]
    async fn review_media_finalize_rejects_anonymous_401() {
        let (_temp, app) = review_guard_app().await;
        let (_, _, manifest_id, _, _) = sample_media_manifest_and_page();
        let resp = app
            .oneshot(
                Request::post(format!(
                    "/api/v1/lfs/libra/media/v1/manifests/{manifest_id}/finalize"
                ))
                .body(Body::empty())
                .expect("request"),
            )
            .await
            .expect("response");
        assert_eq!(
            resp.status(),
            StatusCode::UNAUTHORIZED,
            "anonymous POST /api/v1/lfs/libra/media/v1/manifests/{{manifest_id}}/finalize must return 401"
        );
    }

    // ------------------------------------------------------------------
    // SPB-10: global outermost bot_assertion_guard & 28-route allowlist
    // ------------------------------------------------------------------

    pub(crate) async fn probe_app(
        policy: PushPolicy,
    ) -> (tempfile::TempDir, Router, Storage, std::net::TcpListener) {
        probe_app_with_shutdown(policy, CancellationToken::new()).await
    }

    pub(crate) async fn probe_app_with_shutdown(
        policy: PushPolicy,
        shutdown: CancellationToken,
    ) -> (tempfile::TempDir, Router, Storage, std::net::TcpListener) {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let url = format!("redis://{}", listener.local_addr().unwrap());
        let (dir, app, storage) =
            guard_app(policy, true, "enforce", false, Some((url, shutdown))).await;
        (dir, app, storage, listener)
    }

    pub(crate) async fn bot_guard_app(
        push_policy: PushPolicy,
        bot_auth_enabled: bool,
        cedar_enforcement: &str,
        traces_enabled: bool,
    ) -> (tempfile::TempDir, Router, Storage) {
        guard_app(
            push_policy,
            bot_auth_enabled,
            cedar_enforcement,
            traces_enabled,
            None,
        )
        .await
    }

    async fn guard_app(
        push_policy: PushPolicy,
        bot_auth_enabled: bool,
        cedar_enforcement: &str,
        traces_enabled: bool,
        probe: Option<(String, CancellationToken)>,
    ) -> (tempfile::TempDir, Router, Storage) {
        use tokio_util::sync::CancellationToken;

        use crate::{
            config::{
                BotAuthConfig, OAuthConfig, PushAuth, reload::ConfigHandle, secret::SecretString,
            },
            contract::{
                policy::guard::bot_assertion::tests::{GOLDEN_PRIMARY_KID, GOLDEN_PRIMARY_SECRET},
                vault::integration::vault_core::VaultCore,
            },
            jupiter::{
                service::{lfs_service::LfsService, storage_event_emitter::StorageEventEmitter},
                storage::object_storage::mock_object_storage,
                tests::test_storage_with_config,
            },
        };

        let temp = tempfile::tempdir().expect("tempdir for bot_guard_app");
        let mut config = Config::mock();
        config.monorepo.push_policy = push_policy.clone();
        config.cedar.enforcement = cedar_enforcement.to_string();
        config.traces.enabled = traces_enabled;
        if push_policy == PushPolicy::Trunk {
            config.git.push_auth = Some(PushAuth::None);
            config.git.ssh_receive_pack = Some(false);
        } else {
            config.git.anonymous_access = true;
            config.oauth = Some(OAuthConfig {
                website_api_base_url: "http://127.0.0.1:3000".to_owned(),
                ..OAuthConfig::default()
            });
        }
        if probe.is_some() {
            config.git.anonymous_access = false;
            if push_policy == PushPolicy::Trunk {
                config.git.push_auth = Some(PushAuth::Token);
            }
        }
        config.bot_auth = BotAuthConfig {
            enabled: bot_auth_enabled,
            issuer: "megaui".to_string(),
            audience: "mega2".to_string(),
            kid: Some(GOLDEN_PRIMARY_KID.to_string()),
            hmac_secret: Some(SecretString::new(GOLDEN_PRIMARY_SECRET)),
            previous_kid: None,
            previous_hmac_secret: None,
            max_skew_secs: 10,
        };

        let mut storage = test_storage_with_config(temp.path(), config.clone()).await;
        storage.lfs_service = LfsService {
            lfs_storage: storage.lfs_db_storage(),
            obj_storage: mock_object_storage(),
            storage_event_emitter: StorageEventEmitter::disabled(),
        };

        let (probe_redis, service_shutdown) = match probe {
            Some((url, token)) => (Some(url), token),
            None => (None, CancellationToken::new()),
        };
        let redis_url = probe_redis.unwrap_or_else(|| {
            std::env::var("MEGA_REDIS__URL")
                .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_owned())
        });
        let connection = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open(redis_url).expect("open redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("lazy connection manager");
        let vault = VaultCore::config(storage.vault_storage(), temp.path().join("vault.key"))
            .await
            .expect("init test vault");
        let entity_store = Arc::new(SharedEntityStore::new());
        let config_arc = Arc::new(config.clone());
        let config_handle = ConfigHandle::new(config);
        let ctx = AppContext {
            storage: storage.clone(),
            vault,
            config: config_arc,
            config_handle,
            connection,
            notification_shutdown: CancellationToken::new(),
            service_shutdown,
            entity_store,
            github_sync_worker: None,
        };
        let router = super::app(ctx, "127.0.0.1".to_owned(), 0)
            .await
            .expect("build http_server::app for bot guard test");
        (temp, router, storage)
    }

    fn sign_live_bot_token(scopes: &[&str]) -> String {
        use std::time::{SystemTime, UNIX_EPOCH};

        use crate::contract::policy::guard::bot_assertion::tests::{
            GOLDEN_PRIMARY_KID, GOLDEN_PRIMARY_SECRET, golden_header, sign_hs256_jwt,
        };

        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock")
            .as_secs() as i64;
        let claims = serde_json::json!({
            "iss": "megaui",
            "aud": "mega2",
            "jti": "jti-http-server-spb10",
            "iat": now,
            "exp": now + 60,
            "bot_id": "bot-spb10",
            "bot_slug": "review-bot",
            "delegator_username": "alice",
            "grant_id": "grant-spb10",
            "scopes": scopes,
            "path_prefixes": ["/project"],
        });
        sign_hs256_jwt(
            &golden_header(GOLDEN_PRIMARY_KID),
            &claims,
            GOLDEN_PRIMARY_SECRET,
        )
    }

    #[tokio::test]
    async fn spb10_outer_guard_enforces_401_403_and_blocks_lfs_non_v1_and_write_actor_admin() {
        use crate::contract::policy::guard::bot_assertion::{
            BOT_ASSERTION_HEADER, DelegatedBotContext, bot_assertion_guard,
        };

        let all_scopes_token =
            sign_live_bot_token(&["code:read", "cl:read", "cl:collab_write", "traces:read"]);

        // 1. Without header: O(1) pass-through (existing behavior unchanged).
        let (_tmp_disabled, app_disabled, _) =
            bot_guard_app(PushPolicy::Review, false, "off", false).await;
        let passthrough = app_disabled
            .clone()
            .oneshot(
                Request::get("/api/v1/traces/capabilities")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp");
        assert_eq!(
            passthrough.status(),
            StatusCode::NOT_FOUND,
            "without bot header, disabled traces keeps 404 pass-through"
        );

        // 2. With header when bot_auth.enabled == false -> 401 BEFORE reject_disabled_traces 404.
        for path in [
            "/api/v1/traces/capabilities",
            "/api/v1/lfs/objects/batch",
            "/project/info/refs",
        ] {
            let resp = app_disabled
                .clone()
                .oneshot(
                    Request::get(path)
                        .header(BOT_ASSERTION_HEADER, all_scopes_token.as_str())
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("resp");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "disabled bot_auth must return 401 on {path}"
            );
        }

        // 3. Storage-only (trunk) with header -> 401 on all paths.
        let (_tmp_trunk, app_trunk, _) = bot_guard_app(PushPolicy::Trunk, true, "off", false).await;
        for path in ["/api/v1/tree", "/api/v1/lfs/objects/batch", "/v2/"] {
            let resp = app_trunk
                .clone()
                .oneshot(
                    Request::get(path)
                        .header(BOT_ASSERTION_HEADER, all_scopes_token.as_str())
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("resp");
            assert_eq!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "storage-only must return 401 on {path}"
            );
        }

        // 4. Review + bot_auth enabled + cedar != enforce -> 403 on allowlisted route.
        let (_tmp_shadow, app_shadow, _) =
            bot_guard_app(PushPolicy::Review, true, "shadow", false).await;
        let resp = app_shadow
            .oneshot(
                Request::get("/api/v1/tree")
                    .header(BOT_ASSERTION_HEADER, all_scopes_token.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp");
        assert_eq!(
            resp.status(),
            StatusCode::FORBIDDEN,
            "runtime cedar.enforcement != enforce must return 403"
        );

        // 5. Review + bot_auth enabled + cedar enforce: block /api/v1/lfs/*, /info/lfs/*,
        //    /api/v2/*, /v2/*, Git Smart HTTP, 5 WriteActor admin routes, and non-28 /api/v1 routes.
        let (_tmp_enforce, app_enforce, storage_enforce) =
            bot_guard_app(PushPolicy::Review, true, "enforce", false).await;
        let blocked_routes: &[(Method, &str)] = &[
            (Method::POST, "/api/v1/lfs/objects/batch"),
            (Method::PUT, "/api/v1/lfs/objects/deadbeef"),
            (Method::POST, "/info/lfs/objects/batch"),
            (Method::POST, "/api/v2/snapshots/resolve"),
            (Method::GET, "/v2/"),
            (Method::GET, "/project/info/refs"),
            // 5 WriteActor admin routes (DEP-CPS-02)
            (Method::POST, "/api/v1/repo/clone"),
            (Method::PUT, "/api/v1/commits/deadbeef/binding"),
            (Method::POST, "/api/v1/webhooks"),
            (Method::GET, "/api/v1/webhooks"),
            (Method::DELETE, "/api/v1/webhooks/1"),
            // Non-allowlisted /api/v1 routes
            (Method::GET, "/api/v1/tree/path-can-clone"),
            (Method::POST, "/api/v1/create-entry"),
            (Method::POST, "/api/v1/tags"),
            (Method::POST, "/api/v1/cl/CL1/merge"),
            (Method::POST, "/api/v1/cl/CL1/close"),
            (Method::POST, "/api/v1/cl/CL1/reopen"),
            (Method::POST, "/api/v1/cl/CL1/update-branch"),
            (Method::PUT, "/api/v1/cl/CL1/checks/ci"),
            (Method::GET, "/api/v1/cl/CL1/ci-authz"),
            (Method::POST, "/api/v1/cl/labels"),
            (Method::POST, "/api/v1/merge-queue/add"),
            (Method::POST, "/api/v1/buck/session/start"),
            (Method::POST, "/api/v1/repos/app/artifacts/batch"),
        ];
        for (method, path) in blocked_routes {
            let resp = app_enforce
                .clone()
                .oneshot(
                    Request::builder()
                        .method(method.clone())
                        .uri(*path)
                        .header(BOT_ASSERTION_HEADER, all_scopes_token.as_str())
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("resp");
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "valid bot assertion must be blocked with 403 on {method} {path}"
            );
        }

        // 6. Missing required BotScope on allowlisted traces route returns 403 BEFORE
        //    reject_disabled_traces returns 404.
        let code_only_token = sign_live_bot_token(&["code:read"]);
        let resp_missing_scope = app_enforce
            .clone()
            .oneshot(
                Request::get("/api/v1/traces/capabilities")
                    .header(BOT_ASSERTION_HEADER, code_only_token.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp");
        assert_eq!(
            resp_missing_scope.status(),
            StatusCode::FORBIDDEN,
            "missing traces:read scope must return 403 before reject_disabled_traces 404"
        );

        // With traces:read scope, bot_assertion_guard admits the request and hands it to
        // reject_disabled_traces, which returns 404 when traces.enabled == false.
        let resp_passes_to_traces = app_enforce
            .oneshot(
                Request::get("/api/v1/traces/capabilities")
                    .header(BOT_ASSERTION_HEADER, all_scopes_token.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp");
        assert_eq!(
            resp_passes_to_traces.status(),
            StatusCode::NOT_FOUND,
            "with traces:read scope, request passes bot_assertion_guard into reject_disabled_traces"
        );

        // 7. Verify DelegatedBotContext is injected into Axum request extensions.
        let probe = Router::new()
            .route(
                "/api/v1/tree",
                axum::routing::get(|ext: axum::Extension<DelegatedBotContext>| async move {
                    format!("{}:{}", ext.bot_slug, ext.delegator_username)
                }),
            )
            .layer(middleware::from_fn_with_state(
                storage_enforce,
                bot_assertion_guard,
            ));
        let probe_resp = probe
            .oneshot(
                Request::get("/api/v1/tree")
                    .header(BOT_ASSERTION_HEADER, code_only_token.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("resp");
        assert_eq!(probe_resp.status(), StatusCode::OK);
        let body = axum::body::to_bytes(probe_resp.into_body(), 1024)
            .await
            .expect("body");
        assert_eq!(&body[..], b"review-bot:alice");
    }
}
