use std::{
    fmt,
    io::ErrorKind,
    mem,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, RwLock},
    time::{Duration, SystemTime},
};

use tokio::{
    sync::watch,
    time::{MissedTickBehavior, interval},
};

use crate::{
    common::errors::MegaError,
    config::{ArtifactGcConfig, BuckConfig, Config, LogConfig, NotificationConfig, ViewsConfig},
};

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ConfigReloadReport {
    pub applied_fields: Vec<&'static str>,
    pub restart_required_fields: Vec<&'static str>,
}

impl ConfigReloadReport {
    pub fn applied(&self) -> bool {
        !self.applied_fields.is_empty()
    }

    pub fn requires_restart(&self) -> bool {
        !self.restart_required_fields.is_empty()
    }
}

type ConfigReloadCallback =
    dyn Fn(&Config, &ConfigReloadReport) -> Result<(), MegaError> + Send + Sync + 'static;

#[derive(Clone)]
pub struct ConfigReloadSubscriber {
    name: Arc<str>,
    apply: Arc<ConfigReloadCallback>,
    rollback: Arc<ConfigReloadCallback>,
}

impl ConfigReloadSubscriber {
    pub fn new<N, A, R>(name: N, apply: A, rollback: R) -> Self
    where
        N: Into<String>,
        A: Fn(&Config, &ConfigReloadReport) -> Result<(), MegaError> + Send + Sync + 'static,
        R: Fn(&Config, &ConfigReloadReport) -> Result<(), MegaError> + Send + Sync + 'static,
    {
        Self {
            name: Arc::from(name.into()),
            apply: Arc::new(apply),
            rollback: Arc::new(rollback),
        }
    }

    pub fn name(&self) -> &str {
        &self.name
    }

    fn apply(&self, config: &Config, report: &ConfigReloadReport) -> Result<(), MegaError> {
        (self.apply)(config, report)
    }

    fn rollback(&self, config: &Config, report: &ConfigReloadReport) -> Result<(), MegaError> {
        (self.rollback)(config, report)
    }
}

impl fmt::Debug for ConfigReloadSubscriber {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ConfigReloadSubscriber")
            .field("name", &self.name)
            .finish_non_exhaustive()
    }
}

#[derive(Debug, Clone)]
pub struct ConfigHandle {
    current: Arc<RwLock<Arc<Config>>>,
    subscribers: Arc<RwLock<Vec<ConfigReloadSubscriber>>>,
    reload_lock: Arc<Mutex<()>>,
}

impl ConfigHandle {
    pub fn new(config: Config) -> Self {
        Self::from_arc(Arc::new(config))
    }

    pub fn from_arc(config: Arc<Config>) -> Self {
        Self {
            current: Arc::new(RwLock::new(config)),
            subscribers: Arc::new(RwLock::new(Vec::new())),
            reload_lock: Arc::new(Mutex::new(())),
        }
    }

    pub fn snapshot(&self) -> Result<Arc<Config>, MegaError> {
        let current = self.current.read().map_err(|_| {
            MegaError::Other("config reload snapshot lock was poisoned".to_string())
        })?;

        Ok(Arc::clone(&current))
    }

    pub fn subscribe(&self, subscriber: ConfigReloadSubscriber) -> Result<(), MegaError> {
        self.subscribers
            .write()
            .map_err(|_| {
                MegaError::Other("config reload subscribers lock was poisoned".to_string())
            })?
            .push(subscriber);

        Ok(())
    }

    pub fn reload(&self, candidate: Config) -> Result<ConfigReloadReport, MegaError> {
        let _reload_guard = self.reload_lock.lock().map_err(|_| {
            MegaError::Other("config reload coordination lock was poisoned".to_string())
        })?;

        candidate.validate()?;

        let current = self.snapshot()?;
        let mut next = current.as_ref().clone();
        let mut report = ConfigReloadReport::default();

        apply_log_changes(&current.log, &candidate.log, &mut next.log, &mut report);
        apply_artifact_gc_changes(
            &current.artifacts_gc,
            &candidate.artifacts_gc,
            &mut next.artifacts_gc,
            &mut report,
        );
        apply_views_changes(
            &current.views,
            &candidate.views,
            &mut next.views,
            &mut report,
        );
        apply_buck_changes(&current.buck, &candidate.buck, &mut next.buck, &mut report);
        apply_notification_changes(
            &current.notification,
            &candidate.notification,
            &mut next.notification,
            &mut report,
        );
        if current.mst2.authorization_epoch != candidate.mst2.authorization_epoch {
            next.mst2
                .authorization_epoch
                .clone_from(&candidate.mst2.authorization_epoch);
            report.applied_fields.push("mst2.authorization_epoch");
        }
        if current.mst2.scheduling_enabled != candidate.mst2.scheduling_enabled {
            next.mst2.scheduling_enabled = candidate.mst2.scheduling_enabled;
            report.applied_fields.push("mst2.scheduling_enabled");
        }
        if current.mst2.region_hints_enabled != candidate.mst2.region_hints_enabled {
            next.mst2.region_hints_enabled = candidate.mst2.region_hints_enabled;
            report.applied_fields.push("mst2.region_hints_enabled");
        }
        if current.traces.public_read != candidate.traces.public_read {
            next.traces.public_read = candidate.traces.public_read;
            report.applied_fields.push("traces.public_read");
        }
        if current.mst2.prefetch_streams != candidate.mst2.prefetch_streams {
            report.restart_required_fields.push("mst2.prefetch_streams");
        }
        if current.mst2.hydrate_reserved_streams != candidate.mst2.hydrate_reserved_streams {
            report
                .restart_required_fields
                .push("mst2.hydrate_reserved_streams");
        }
        if current.mst2.auth_token != candidate.mst2.auth_token {
            report.restart_required_fields.push("mst2.auth_token");
        }
        collect_database_restart_fields(&current, &candidate, &mut report);
        collect_redis_restart_fields(&current, &candidate, &mut report);
        collect_static_restart_fields(&current, &candidate, &mut report);
        preserve_traces_deployment_id(&current, &mut next);

        if report.applied() {
            let next = Arc::new(next);
            let subscribers = self.reload_subscribers()?;
            apply_subscribers(&subscribers, &current, &next, &report)?;

            let mut current = self.current.write().map_err(|_| {
                MegaError::Other("config reload update lock was poisoned".to_string())
            })?;
            *current = next;
        }

        Ok(report)
    }

    pub fn reload_from_path(
        &self,
        path: &Path,
        profile_path: Option<&Path>,
    ) -> Result<ConfigReloadReport, MegaError> {
        let path = path.to_str().ok_or_else(|| {
            MegaError::Other(format!("Config path contains invalid UTF-8: {:?}", path))
        })?;
        let candidate = Config::new_with_profile(path, profile_path)?;

        self.reload(candidate)
    }

    fn reload_subscribers(&self) -> Result<Vec<ConfigReloadSubscriber>, MegaError> {
        let subscribers = self.subscribers.read().map_err(|_| {
            MegaError::Other("config reload subscribers lock was poisoned".to_string())
        })?;

        Ok(subscribers.clone())
    }
}

#[derive(Debug, Clone)]
pub struct ConfigReloadWatcher {
    handle: ConfigHandle,
    config_path: PathBuf,
    profile_path: Option<PathBuf>,
    poll_interval: Duration,
    watched_files: Vec<WatchedConfigFile>,
}

impl ConfigReloadWatcher {
    pub async fn new(
        handle: ConfigHandle,
        config_path: PathBuf,
        profile_path: Option<PathBuf>,
        poll_interval: Duration,
    ) -> Result<Self, MegaError> {
        if poll_interval.is_zero() {
            return Err(MegaError::Other(
                "config reload watcher poll interval must be greater than zero".to_string(),
            ));
        }

        let watched_files = load_watched_files(&config_path, profile_path.as_deref()).await?;

        Ok(Self {
            handle,
            config_path,
            profile_path,
            poll_interval,
            watched_files,
        })
    }

    pub async fn poll_once(&mut self) -> Result<Option<ConfigReloadReport>, MegaError> {
        if !self.refresh_watched_files().await? {
            return Ok(None);
        }

        self.handle
            .reload_from_path(&self.config_path, self.profile_path.as_deref())
            .map(Some)
    }

    pub async fn run_until_shutdown(
        mut self,
        mut shutdown: watch::Receiver<bool>,
    ) -> Result<(), MegaError> {
        let mut ticker = interval(self.poll_interval);
        ticker.set_missed_tick_behavior(MissedTickBehavior::Delay);

        loop {
            tokio::select! {
                changed = shutdown.changed() => {
                    if changed.is_err() || *shutdown.borrow() {
                        return Ok(());
                    }
                }
                _ = ticker.tick() => {
                    match self.poll_once().await {
                        Ok(Some(report)) => {
                            tracing::info!(
                                applied_fields = ?report.applied_fields,
                                restart_required_fields = ?report.restart_required_fields,
                                "config reload watcher applied changed config"
                            );
                        }
                        Ok(None) => {}
                        Err(error) => {
                            tracing::warn!(
                                error = %error,
                                "config reload watcher rejected changed config"
                            );
                        }
                    }
                }
            }
        }
    }

    async fn refresh_watched_files(&mut self) -> Result<bool, MegaError> {
        let mut changed = false;

        for watched_file in &mut self.watched_files {
            let signature = file_signature(&watched_file.path).await?;
            if watched_file.signature != signature {
                watched_file.signature = signature;
                changed = true;
            }
        }

        Ok(changed)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct WatchedConfigFile {
    path: PathBuf,
    signature: Option<FileSignature>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FileSignature {
    modified: Option<SystemTime>,
    len: u64,
}

async fn load_watched_files(
    config_path: &Path,
    profile_path: Option<&Path>,
) -> Result<Vec<WatchedConfigFile>, MegaError> {
    let mut watched_files = Vec::with_capacity(if profile_path.is_some() { 2 } else { 1 });
    watched_files.push(WatchedConfigFile {
        path: config_path.to_path_buf(),
        signature: file_signature(config_path).await?,
    });

    if let Some(profile_path) = profile_path {
        watched_files.push(WatchedConfigFile {
            path: profile_path.to_path_buf(),
            signature: file_signature(profile_path).await?,
        });
    }

    Ok(watched_files)
}

async fn file_signature(path: &Path) -> Result<Option<FileSignature>, MegaError> {
    match tokio::fs::metadata(path).await {
        Ok(metadata) => Ok(Some(FileSignature {
            modified: metadata.modified().ok(),
            len: metadata.len(),
        })),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn apply_subscribers(
    subscribers: &[ConfigReloadSubscriber],
    current: &Config,
    next: &Config,
    report: &ConfigReloadReport,
) -> Result<(), MegaError> {
    let mut applied = Vec::new();

    for subscriber in subscribers {
        if let Err(apply_error) = subscriber.apply(next, report) {
            let rollback_error = rollback_subscribers(subscriber, &applied, current, report);
            let mut message = format!(
                "config reload subscriber '{}' failed: {apply_error}",
                subscriber.name()
            );
            if let Some(rollback_error) = rollback_error {
                message.push_str("; ");
                message.push_str(&rollback_error);
            }

            return Err(MegaError::Other(message));
        }
        applied.push(subscriber.clone());
    }

    Ok(())
}

fn rollback_subscribers(
    failed: &ConfigReloadSubscriber,
    applied: &[ConfigReloadSubscriber],
    current: &Config,
    report: &ConfigReloadReport,
) -> Option<String> {
    let mut rollback_errors = Vec::new();

    for subscriber in std::iter::once(failed).chain(applied.iter().rev()) {
        if let Err(error) = subscriber.rollback(current, report) {
            rollback_errors.push(format!(
                "rollback for config reload subscriber '{}' failed: {error}",
                subscriber.name()
            ));
        }
    }

    if rollback_errors.is_empty() {
        None
    } else {
        Some(rollback_errors.join("; "))
    }
}

fn apply_log_changes(
    current: &LogConfig,
    candidate: &LogConfig,
    next: &mut LogConfig,
    report: &mut ConfigReloadReport,
) {
    if current.format != candidate.format {
        report.restart_required_fields.push("log.format");
    }
    if current.level != candidate.level {
        next.level.clone_from(&candidate.level);
        report.applied_fields.push("log.level");
    }
    if current.print_std != candidate.print_std {
        next.print_std = candidate.print_std;
        report.applied_fields.push("log.print_std");
    }
    if current.with_ansi != candidate.with_ansi {
        next.with_ansi = candidate.with_ansi;
        report.applied_fields.push("log.with_ansi");
    }
}

fn apply_artifact_gc_changes(
    current: &ArtifactGcConfig,
    candidate: &ArtifactGcConfig,
    next: &mut ArtifactGcConfig,
    report: &mut ConfigReloadReport,
) {
    if !current.enable && candidate.enable {
        collect_artifact_gc_restart_fields(current, candidate, report);
        return;
    }

    if current.enable != candidate.enable {
        next.enable = candidate.enable;
        report.applied_fields.push("artifacts_gc.enable");
    }
    if current.interval_secs != candidate.interval_secs {
        next.interval_secs = candidate.interval_secs;
        report.applied_fields.push("artifacts_gc.interval_secs");
    }
    if current.grace_secs != candidate.grace_secs {
        next.grace_secs = candidate.grace_secs;
        report.applied_fields.push("artifacts_gc.grace_secs");
    }
    if current.batch_limit != candidate.batch_limit {
        next.batch_limit = candidate.batch_limit;
        report.applied_fields.push("artifacts_gc.batch_limit");
    }
}

fn apply_views_changes(
    current: &ViewsConfig,
    candidate: &ViewsConfig,
    next: &mut ViewsConfig,
    report: &mut ConfigReloadReport,
) {
    if current.enabled != candidate.enabled {
        report.restart_required_fields.push("views.enabled");
    }
    if current.worker_interval_secs != candidate.worker_interval_secs {
        next.worker_interval_secs = candidate.worker_interval_secs;
        report.applied_fields.push("views.worker_interval_secs");
    }
    if current.batch_size != candidate.batch_size {
        next.batch_size = candidate.batch_size;
        report.applied_fields.push("views.batch_size");
    }
    if current.max_append_walk != candidate.max_append_walk {
        next.max_append_walk = candidate.max_append_walk;
        report.applied_fields.push("views.max_append_walk");
    }
    if current.sync_catch_up_commits != candidate.sync_catch_up_commits {
        next.sync_catch_up_commits = candidate.sync_catch_up_commits;
        report.applied_fields.push("views.sync_catch_up_commits");
    }
    if current.max_filters != candidate.max_filters {
        next.max_filters = candidate.max_filters;
        report.applied_fields.push("views.max_filters");
    }
    if current.max_concurrent_cold_starts != candidate.max_concurrent_cold_starts {
        next.max_concurrent_cold_starts = candidate.max_concurrent_cold_starts;
        report
            .applied_fields
            .push("views.max_concurrent_cold_starts");
    }
    if current.register_rate_per_token != candidate.register_rate_per_token {
        next.register_rate_per_token = candidate.register_rate_per_token;
        report.applied_fields.push("views.register_rate_per_token");
    }
    if current.allow_anonymous_register != candidate.allow_anonymous_register {
        report
            .restart_required_fields
            .push("views.allow_anonymous_register");
    }
}

fn apply_buck_changes(
    current: &Option<BuckConfig>,
    candidate: &Option<BuckConfig>,
    next: &mut Option<BuckConfig>,
    report: &mut ConfigReloadReport,
) {
    let current = current.clone().unwrap_or_default();
    let candidate = candidate.clone().unwrap_or_default();

    if !current.enable_session_cleanup && candidate.enable_session_cleanup {
        collect_buck_cleanup_restart_fields(&current, &candidate, report);
    } else {
        apply_buck_cleanup_changes(&current, &candidate, next, report);
    }
    collect_buck_restart_fields(&current, &candidate, report);
}

fn apply_buck_cleanup_changes(
    current: &BuckConfig,
    candidate: &BuckConfig,
    next: &mut Option<BuckConfig>,
    report: &mut ConfigReloadReport,
) {
    if current.enable_session_cleanup != candidate.enable_session_cleanup {
        next.get_or_insert_with(BuckConfig::default)
            .enable_session_cleanup = candidate.enable_session_cleanup;
        report.applied_fields.push("buck.enable_session_cleanup");
    }
    if current.cleanup_interval != candidate.cleanup_interval {
        next.get_or_insert_with(BuckConfig::default)
            .cleanup_interval = candidate.cleanup_interval;
        report.applied_fields.push("buck.cleanup_interval");
    }
    if current.completed_retention_days != candidate.completed_retention_days {
        next.get_or_insert_with(BuckConfig::default)
            .completed_retention_days = candidate.completed_retention_days;
        report.applied_fields.push("buck.completed_retention_days");
    }
}

/// Notification delivery settings are read live from the config snapshot.
fn apply_notification_changes(
    current: &Option<NotificationConfig>,
    candidate: &Option<NotificationConfig>,
    next: &mut Option<NotificationConfig>,
    report: &mut ConfigReloadReport,
) {
    if current == candidate {
        return;
    }

    let current_enabled = notification_enabled(current);
    let candidate_enabled = notification_enabled(candidate);

    *next = candidate.clone();

    if current_enabled != candidate_enabled {
        report.applied_fields.push("notification.enabled");
    }
}

fn notification_enabled(config: &Option<NotificationConfig>) -> bool {
    config.as_ref().map(|c| c.enabled).unwrap_or(true)
}

fn collect_artifact_gc_restart_fields(
    current: &ArtifactGcConfig,
    candidate: &ArtifactGcConfig,
    report: &mut ConfigReloadReport,
) {
    if current.enable != candidate.enable {
        report.restart_required_fields.push("artifacts_gc.enable");
    }
    if current.interval_secs != candidate.interval_secs {
        report
            .restart_required_fields
            .push("artifacts_gc.interval_secs");
    }
    if current.grace_secs != candidate.grace_secs {
        report
            .restart_required_fields
            .push("artifacts_gc.grace_secs");
    }
    if current.batch_limit != candidate.batch_limit {
        report
            .restart_required_fields
            .push("artifacts_gc.batch_limit");
    }
}

fn collect_buck_cleanup_restart_fields(
    current: &BuckConfig,
    candidate: &BuckConfig,
    report: &mut ConfigReloadReport,
) {
    if current.enable_session_cleanup != candidate.enable_session_cleanup {
        report
            .restart_required_fields
            .push("buck.enable_session_cleanup");
    }
    if current.cleanup_interval != candidate.cleanup_interval {
        report.restart_required_fields.push("buck.cleanup_interval");
    }
    if current.completed_retention_days != candidate.completed_retention_days {
        report
            .restart_required_fields
            .push("buck.completed_retention_days");
    }
}

fn collect_buck_restart_fields(
    current: &BuckConfig,
    candidate: &BuckConfig,
    report: &mut ConfigReloadReport,
) {
    if current.session_timeout != candidate.session_timeout {
        report.restart_required_fields.push("buck.session_timeout");
    }
    if current.max_file_size != candidate.max_file_size {
        report.restart_required_fields.push("buck.max_file_size");
    }
    if current.max_files != candidate.max_files {
        report.restart_required_fields.push("buck.max_files");
    }
    if current.max_concurrent_uploads != candidate.max_concurrent_uploads {
        report
            .restart_required_fields
            .push("buck.max_concurrent_uploads");
    }
    if current.upload_concurrency_limit != candidate.upload_concurrency_limit {
        report
            .restart_required_fields
            .push("buck.upload_concurrency_limit");
    }
    if current.large_file_concurrency_limit != candidate.large_file_concurrency_limit {
        report
            .restart_required_fields
            .push("buck.large_file_concurrency_limit");
    }
    if current.large_file_threshold != candidate.large_file_threshold {
        report
            .restart_required_fields
            .push("buck.large_file_threshold");
    }
}

fn collect_database_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.database.db_type != candidate.database.db_type {
        report.restart_required_fields.push("database.db_type");
    }
    if current.database.db_url != candidate.database.db_url {
        report.restart_required_fields.push("database.db_url");
    }
    if current.database.max_connection != candidate.database.max_connection {
        report
            .restart_required_fields
            .push("database.max_connection");
    }
    if current.database.min_connection != candidate.database.min_connection {
        report
            .restart_required_fields
            .push("database.min_connection");
    }
    if current.database.acquire_timeout != candidate.database.acquire_timeout {
        report
            .restart_required_fields
            .push("database.acquire_timeout");
    }
    if current.database.connect_timeout != candidate.database.connect_timeout {
        report
            .restart_required_fields
            .push("database.connect_timeout");
    }
    if current.database.auto_migrate != candidate.database.auto_migrate {
        report.restart_required_fields.push("database.auto_migrate");
    }
    if current.database.sqlx_logging != candidate.database.sqlx_logging {
        report.restart_required_fields.push("database.sqlx_logging");
    }
}

fn collect_redis_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.redis.url != candidate.redis.url {
        report.restart_required_fields.push("redis.url");
    }
}

fn collect_static_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.mst2.frame_cache_bytes != candidate.mst2.frame_cache_bytes {
        report
            .restart_required_fields
            .push("mst2.frame_cache_bytes");
    }
    if current.mst2.frame_cache_dir != candidate.mst2.frame_cache_dir {
        report.restart_required_fields.push("mst2.frame_cache_dir");
    }
    if current.mst2.writer_epoch != candidate.mst2.writer_epoch {
        report.restart_required_fields.push("mst2.writer_epoch");
    }
    if current.mst2.local_build_receipts != candidate.mst2.local_build_receipts {
        report
            .restart_required_fields
            .push("mst2.local_build_receipts");
    }
    if current.mst2.fixed_build_views != candidate.mst2.fixed_build_views {
        report
            .restart_required_fields
            .push("mst2.fixed_build_views");
    }
    if current.mst2.publication_enabled != candidate.mst2.publication_enabled {
        report
            .restart_required_fields
            .push("mst2.publication_enabled");
    }
    // The startup GitRetentionPort check and the prepare budget are bound once.
    if current.mst2.reclamation_mode != candidate.mst2.reclamation_mode {
        report.restart_required_fields.push("mst2.reclamation_mode");
    }
    if current.mst2.max_retention_bytes != candidate.mst2.max_retention_bytes {
        report
            .restart_required_fields
            .push("mst2.max_retention_bytes");
    }
    if current.mst2.projection_observation_enabled != candidate.mst2.projection_observation_enabled
    {
        report
            .restart_required_fields
            .push("mst2.projection_observation_enabled");
    }
    if current.artifacts.enabled != candidate.artifacts.enabled {
        report.restart_required_fields.push("artifacts.enabled");
    }
    if current
        .vault
        .as_ref()
        .and_then(|v| v.core_key_path.as_deref())
        != candidate
            .vault
            .as_ref()
            .and_then(|v| v.core_key_path.as_deref())
    {
        report.restart_required_fields.push("vault.core_key_path");
    }
    if current.base_dir != candidate.base_dir {
        report.restart_required_fields.push("base_dir");
    }
    if current.oci.max_upload_chunk_bytes != candidate.oci.max_upload_chunk_bytes {
        report
            .restart_required_fields
            .push("oci.max_upload_chunk_bytes");
    }

    collect_monorepo_restart_fields(current, candidate, report);
    collect_git_restart_fields(current, candidate, report);
    collect_pack_restart_fields(current, candidate, report);
    collect_lfs_restart_fields(current, candidate, report);
    collect_blame_restart_fields(current, candidate, report);
    collect_object_storage_restart_fields(current, candidate, report);
    collect_oauth_restart_fields(current, candidate, report);
    collect_storage_events_restart_fields(current, candidate, report);
    collect_github_sync_restart_fields(current, candidate, report);
    collect_traces_restart_fields(current, candidate, report);
    collect_ci_checks_restart_fields(current, candidate, report);
    collect_webhook_delivery_restart_fields(current, candidate, report);
    collect_bot_auth_restart_fields(current, candidate, report);
    if current.cedar.enforcement != candidate.cedar.enforcement {
        report.restart_required_fields.push("cedar.enforcement");
    }
}

fn collect_bot_auth_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.bot_auth.enabled != candidate.bot_auth.enabled {
        report.restart_required_fields.push("bot_auth.enabled");
    }
    if current.bot_auth.issuer != candidate.bot_auth.issuer {
        report.restart_required_fields.push("bot_auth.issuer");
    }
    if current.bot_auth.audience != candidate.bot_auth.audience {
        report.restart_required_fields.push("bot_auth.audience");
    }
    if current.bot_auth.kid != candidate.bot_auth.kid {
        report.restart_required_fields.push("bot_auth.kid");
    }
    if current.bot_auth.hmac_secret != candidate.bot_auth.hmac_secret {
        report.restart_required_fields.push("bot_auth.hmac_secret");
    }
    if current.bot_auth.previous_kid != candidate.bot_auth.previous_kid {
        report.restart_required_fields.push("bot_auth.previous_kid");
    }
    if current.bot_auth.previous_hmac_secret != candidate.bot_auth.previous_hmac_secret {
        report
            .restart_required_fields
            .push("bot_auth.previous_hmac_secret");
    }
    if current.bot_auth.max_skew_secs != candidate.bot_auth.max_skew_secs {
        report
            .restart_required_fields
            .push("bot_auth.max_skew_secs");
    }
}

fn collect_webhook_delivery_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.webhook_delivery.allow_http != candidate.webhook_delivery.allow_http {
        report
            .restart_required_fields
            .push("webhook_delivery.allow_http");
    }
    if current.webhook_delivery.allow_loopback != candidate.webhook_delivery.allow_loopback {
        report
            .restart_required_fields
            .push("webhook_delivery.allow_loopback");
    }
    if current.webhook_delivery.allowed_private_cidrs
        != candidate.webhook_delivery.allowed_private_cidrs
    {
        report
            .restart_required_fields
            .push("webhook_delivery.allowed_private_cidrs");
    }
    if current.webhook_delivery.total_deadline_secs
        != candidate.webhook_delivery.total_deadline_secs
    {
        report
            .restart_required_fields
            .push("webhook_delivery.total_deadline_secs");
    }
    if current.webhook_delivery.outbox_lease_secs != candidate.webhook_delivery.outbox_lease_secs {
        report
            .restart_required_fields
            .push("webhook_delivery.outbox_lease_secs");
    }
    if current.webhook_delivery.max_in_flight != candidate.webhook_delivery.max_in_flight {
        report
            .restart_required_fields
            .push("webhook_delivery.max_in_flight");
    }
    if current.webhook_delivery.max_redrive_age_secs
        != candidate.webhook_delivery.max_redrive_age_secs
    {
        report
            .restart_required_fields
            .push("webhook_delivery.max_redrive_age_secs");
    }
}

fn collect_ci_checks_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.ci_checks.enabled != candidate.ci_checks.enabled {
        report.restart_required_fields.push("ci_checks.enabled");
    }
    if current.ci_checks.hmac_secret != candidate.ci_checks.hmac_secret {
        report.restart_required_fields.push("ci_checks.hmac_secret");
    }
    if current.ci_checks.max_skew_secs != candidate.ci_checks.max_skew_secs {
        report
            .restart_required_fields
            .push("ci_checks.max_skew_secs");
    }
    if current.ci_checks.nonce_retention_secs != candidate.ci_checks.nonce_retention_secs {
        report
            .restart_required_fields
            .push("ci_checks.nonce_retention_secs");
    }
}

fn preserve_traces_deployment_id(current: &Config, next: &mut Config) {
    next.traces.server_id.clone_from(&current.traces.server_id);
}

fn collect_traces_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.traces.enabled != candidate.traces.enabled {
        report.restart_required_fields.push("traces.enabled");
    }
    if current.traces.server_id != candidate.traces.server_id {
        report.restart_required_fields.push("traces.server_id");
    }
    if current.traces.scope != candidate.traces.scope {
        report.restart_required_fields.push("traces.scope");
    }
}

fn collect_monorepo_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.monorepo.import_dir != candidate.monorepo.import_dir {
        report.restart_required_fields.push("monorepo.import_dir");
    }
    if current.monorepo.admin != candidate.monorepo.admin {
        report.restart_required_fields.push("monorepo.admin");
    }
    if current.monorepo.root_dirs != candidate.monorepo.root_dirs {
        report.restart_required_fields.push("monorepo.root_dirs");
    }
    if current.monorepo.object_format != candidate.monorepo.object_format {
        report
            .restart_required_fields
            .push("monorepo.object_format");
    }
    if current.monorepo.rename.similarity_threshold
        != candidate.monorepo.rename.similarity_threshold
    {
        report
            .restart_required_fields
            .push("monorepo.rename.similarity_threshold");
    }
    if current.monorepo.rename.rename_limit != candidate.monorepo.rename.rename_limit {
        report
            .restart_required_fields
            .push("monorepo.rename.rename_limit");
    }
    if current.monorepo.push_policy != candidate.monorepo.push_policy {
        report.restart_required_fields.push("monorepo.push_policy");
    }
    if current.monorepo.max_push_commits != candidate.monorepo.max_push_commits {
        report
            .restart_required_fields
            .push("monorepo.max_push_commits");
    }
}

fn collect_git_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.git.anonymous_access != candidate.git.anonymous_access {
        report.restart_required_fields.push("git.anonymous_access");
    }
    if current.git.push_auth != candidate.git.push_auth {
        report.restart_required_fields.push("git.push_auth");
    }
    if current.git.push_tokens != candidate.git.push_tokens {
        report.restart_required_fields.push("git.push_tokens");
    }
    if current.git.ssh_receive_pack != candidate.git.ssh_receive_pack {
        report.restart_required_fields.push("git.ssh_receive_pack");
    }
}

fn collect_pack_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.pack.pack_decode_mem_size != candidate.pack.pack_decode_mem_size {
        report
            .restart_required_fields
            .push("pack.pack_decode_mem_size");
    }
    if current.pack.pack_decode_disk_size != candidate.pack.pack_decode_disk_size {
        report
            .restart_required_fields
            .push("pack.pack_decode_disk_size");
    }
    if current.pack.pack_decode_cache_path != candidate.pack.pack_decode_cache_path {
        report
            .restart_required_fields
            .push("pack.pack_decode_cache_path");
    }
    if current.pack.clean_cache_after_decode != candidate.pack.clean_cache_after_decode {
        report
            .restart_required_fields
            .push("pack.clean_cache_after_decode");
    }
    if current.pack.channel_message_size != candidate.pack.channel_message_size {
        report
            .restart_required_fields
            .push("pack.channel_message_size");
    }
    if current.pack.save_entry_concurrency != candidate.pack.save_entry_concurrency {
        report
            .restart_required_fields
            .push("pack.save_entry_concurrency");
    }
}

fn collect_lfs_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.lfs.local.lfs_file_path != candidate.lfs.local.lfs_file_path {
        report
            .restart_required_fields
            .push("lfs.local.lfs_file_path");
    }
    if current.lfs.ssh.http_url != candidate.lfs.ssh.http_url {
        report.restart_required_fields.push("lfs.ssh.http_url");
    }
}

fn collect_blame_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.blame.max_lines_threshold != candidate.blame.max_lines_threshold {
        report
            .restart_required_fields
            .push("blame.max_lines_threshold");
    }
    if current.blame.max_size_threshold != candidate.blame.max_size_threshold {
        report
            .restart_required_fields
            .push("blame.max_size_threshold");
    }
    if current.blame.default_chunk_size != candidate.blame.default_chunk_size {
        report
            .restart_required_fields
            .push("blame.default_chunk_size");
    }
    if current.blame.max_commits_in_memory != candidate.blame.max_commits_in_memory {
        report
            .restart_required_fields
            .push("blame.max_commits_in_memory");
    }
    if current.blame.enable_caching != candidate.blame.enable_caching {
        report.restart_required_fields.push("blame.enable_caching");
    }
}

fn collect_object_storage_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if mem::discriminant(&current.object_storage.storage_type)
        != mem::discriminant(&candidate.object_storage.storage_type)
    {
        report
            .restart_required_fields
            .push("object_storage.storage_type");
    }
    if current.object_storage.local.root_dir != candidate.object_storage.local.root_dir {
        report
            .restart_required_fields
            .push("object_storage.local.root_dir");
    }
    if current.object_storage.s3.region != candidate.object_storage.s3.region {
        report
            .restart_required_fields
            .push("object_storage.s3.region");
    }
    if current.object_storage.s3.bucket != candidate.object_storage.s3.bucket {
        report
            .restart_required_fields
            .push("object_storage.s3.bucket");
    }
    if current.object_storage.s3.access_key_id != candidate.object_storage.s3.access_key_id {
        report
            .restart_required_fields
            .push("object_storage.s3.access_key_id");
    }
    if current.object_storage.s3.secret_access_key != candidate.object_storage.s3.secret_access_key
    {
        report
            .restart_required_fields
            .push("object_storage.s3.secret_access_key");
    }
    if current.object_storage.s3.endpoint_url != candidate.object_storage.s3.endpoint_url {
        report
            .restart_required_fields
            .push("object_storage.s3.endpoint_url");
    }
    if current.object_storage.s3.public_endpoint_url
        != candidate.object_storage.s3.public_endpoint_url
    {
        report
            .restart_required_fields
            .push("object_storage.s3.public_endpoint_url");
    }
    if current.object_storage.gcs.bucket != candidate.object_storage.gcs.bucket {
        report
            .restart_required_fields
            .push("object_storage.gcs.bucket");
    }
}

fn collect_oauth_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    match (&current.oauth, &candidate.oauth) {
        (None, None) => {}
        (None, Some(_)) | (Some(_), None) => report.restart_required_fields.push("oauth"),
        (Some(current), Some(candidate)) => {
            if current.allowed_cors_origins != candidate.allowed_cors_origins {
                report
                    .restart_required_fields
                    .push("oauth.allowed_cors_origins");
            }
            if current.website_api_base_url != candidate.website_api_base_url {
                report
                    .restart_required_fields
                    .push("oauth.website_api_base_url");
            }
            if current.internal_admin_token != candidate.internal_admin_token {
                report
                    .restart_required_fields
                    .push("oauth.internal_admin_token");
            }
            if current.session_cookie_names != candidate.session_cookie_names {
                report
                    .restart_required_fields
                    .push("oauth.session_cookie_names");
            }
        }
    }
}

fn collect_github_sync_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.github_sync.enabled != candidate.github_sync.enabled {
        report.restart_required_fields.push("github_sync.enabled");
    }
    if current.github_sync.ssh_host != candidate.github_sync.ssh_host {
        report.restart_required_fields.push("github_sync.ssh_host");
    }
    if current.github_sync.ssh_user != candidate.github_sync.ssh_user {
        report.restart_required_fields.push("github_sync.ssh_user");
    }
    if current.github_sync.ssh_host_key != candidate.github_sync.ssh_host_key {
        report
            .restart_required_fields
            .push("github_sync.ssh_host_key");
    }
    if current.github_sync.ssh_key_ref != candidate.github_sync.ssh_key_ref {
        report
            .restart_required_fields
            .push("github_sync.ssh_key_ref");
    }
    if current.github_sync.bindings != candidate.github_sync.bindings {
        report.restart_required_fields.push("github_sync.bindings");
    }
    if current.github_sync.operator_tokens != candidate.github_sync.operator_tokens {
        report
            .restart_required_fields
            .push("github_sync.operator_tokens");
    }
    if current.github_sync.advertise_timeout_seconds
        != candidate.github_sync.advertise_timeout_seconds
    {
        report
            .restart_required_fields
            .push("github_sync.advertise_timeout_seconds");
    }
    if current.github_sync.send_timeout_seconds != candidate.github_sync.send_timeout_seconds {
        report
            .restart_required_fields
            .push("github_sync.send_timeout_seconds");
    }
    if current.github_sync.report_timeout_seconds != candidate.github_sync.report_timeout_seconds {
        report
            .restart_required_fields
            .push("github_sync.report_timeout_seconds");
    }
    if current.github_sync.exit_timeout_seconds != candidate.github_sync.exit_timeout_seconds {
        report
            .restart_required_fields
            .push("github_sync.exit_timeout_seconds");
    }
    if current.github_sync.diagnostic_budget_bytes != candidate.github_sync.diagnostic_budget_bytes
    {
        report
            .restart_required_fields
            .push("github_sync.diagnostic_budget_bytes");
    }
    if current.github_sync.poll_interval_seconds != candidate.github_sync.poll_interval_seconds {
        report
            .restart_required_fields
            .push("github_sync.poll_interval_seconds");
    }
}

fn collect_storage_events_restart_fields(
    current: &Config,
    candidate: &Config,
    report: &mut ConfigReloadReport,
) {
    if current.storage_events.enabled != candidate.storage_events.enabled {
        report
            .restart_required_fields
            .push("storage_events.enabled");
    }
    if current.storage_events.installation_id != candidate.storage_events.installation_id {
        report
            .restart_required_fields
            .push("storage_events.installation_id");
    }
    if current.storage_events.max_in_flight != candidate.storage_events.max_in_flight {
        report
            .restart_required_fields
            .push("storage_events.max_in_flight");
    }
    if current.storage_events.connect_timeout_seconds
        != candidate.storage_events.connect_timeout_seconds
    {
        report
            .restart_required_fields
            .push("storage_events.connect_timeout_seconds");
    }
    if current.storage_events.request_timeout_seconds
        != candidate.storage_events.request_timeout_seconds
    {
        report
            .restart_required_fields
            .push("storage_events.request_timeout_seconds");
    }
    if current.storage_events.shutdown_grace_seconds
        != candidate.storage_events.shutdown_grace_seconds
    {
        report
            .restart_required_fields
            .push("storage_events.shutdown_grace_seconds");
    }
    if current.storage_events.targets != candidate.storage_events.targets {
        report
            .restart_required_fields
            .push("storage_events.targets");
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use crate::config::{
        ArtifactGcConfig, BuckConfig, GithubSyncBinding, GithubSyncConfig, PushAuth, PushPolicy,
        StorageEventsTargetConfig, ViewsConfig,
        template::config_init_template,
        testing::{EnvVarGuard, env_lock, isolated_config},
    };

    fn test_runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("test runtime")
    }

    fn trunk_views_config(base_dir: impl AsRef<Path>) -> Config {
        let mut config = isolated_config(base_dir);
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.git.push_auth = Some(PushAuth::None);
        config.git.ssh_receive_pack = Some(false);
        config.cedar.enforcement = "off".to_string();
        config
    }

    #[test]
    fn views_reload_follows_design() {
        for (field, value) in [
            ("worker_interval_secs", 11),
            ("batch_size", 1_001),
            ("max_append_walk", 1_001),
            ("sync_catch_up_commits", 65),
            ("max_filters", 101),
            ("max_concurrent_cold_starts", 3),
            ("register_rate_per_token", 11),
        ] {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let handle = ConfigHandle::new(trunk_views_config(temp_dir.path()));
            let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
            match field {
                "worker_interval_secs" => candidate.views.worker_interval_secs = value,
                "batch_size" => candidate.views.batch_size = value,
                "max_append_walk" => candidate.views.max_append_walk = value,
                "sync_catch_up_commits" => candidate.views.sync_catch_up_commits = value,
                "max_filters" => candidate.views.max_filters = value,
                "max_concurrent_cold_starts" => {
                    candidate.views.max_concurrent_cold_starts = value;
                }
                "register_rate_per_token" => candidate.views.register_rate_per_token = value,
                _ => unreachable!("declared hot views field"),
            }

            let report = handle.reload(candidate).expect("reload");
            let snapshot = handle.snapshot().expect("snapshot after reload");
            let expected = format!("views.{field}");
            assert_eq!(report.applied_fields, vec![expected.as_str()]);
            assert!(report.restart_required_fields.is_empty());
            match field {
                "worker_interval_secs" => assert_eq!(snapshot.views.worker_interval_secs, value),
                "batch_size" => assert_eq!(snapshot.views.batch_size, value),
                "max_append_walk" => assert_eq!(snapshot.views.max_append_walk, value),
                "sync_catch_up_commits" => {
                    assert_eq!(snapshot.views.sync_catch_up_commits, value)
                }
                "max_filters" => assert_eq!(snapshot.views.max_filters, value),
                "max_concurrent_cold_starts" => {
                    assert_eq!(snapshot.views.max_concurrent_cold_starts, value)
                }
                "register_rate_per_token" => {
                    assert_eq!(snapshot.views.register_rate_per_token, value)
                }
                _ => unreachable!("declared hot views field"),
            }
        }

        for (field, current_true) in [
            ("enabled", false),
            ("enabled", true),
            ("allow_anonymous_register", false),
            ("allow_anonymous_register", true),
        ] {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let mut current = trunk_views_config(temp_dir.path());
            match field {
                "enabled" => current.views.enabled = current_true,
                "allow_anonymous_register" => {
                    current.views.allow_anonymous_register = current_true;
                }
                _ => unreachable!("declared restart views field"),
            }
            let handle = ConfigHandle::new(current.clone());
            let before = handle.snapshot().expect("snapshot before reload");
            let mut candidate = before.as_ref().clone();
            match field {
                "enabled" => candidate.views.enabled = !current_true,
                "allow_anonymous_register" => {
                    candidate.views.allow_anonymous_register = !current_true;
                }
                _ => unreachable!("declared restart views field"),
            }

            let report = handle.reload(candidate).expect("reload");
            let snapshot = handle.snapshot().expect("snapshot after reload");
            assert!(report.applied_fields.is_empty());
            assert_eq!(
                report.restart_required_fields,
                vec![match field {
                    "enabled" => "views.enabled",
                    "allow_anonymous_register" => "views.allow_anonymous_register",
                    _ => unreachable!("declared restart views field"),
                }]
            );
            assert!(Arc::ptr_eq(&before, &snapshot));
            assert_eq!(snapshot.views, current.views);
        }

        let temp_dir = tempfile::tempdir().expect("temp dir");
        let handle = ConfigHandle::new(trunk_views_config(temp_dir.path()));
        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.views.enabled = true;
        candidate.views.batch_size = 1_001;
        let report = handle.reload(candidate).expect("reload");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        assert_eq!(report.applied_fields, vec!["views.batch_size"]);
        assert_eq!(report.restart_required_fields, vec!["views.enabled"]);
        assert_eq!(snapshot.views.batch_size, 1_001);
        assert!(!snapshot.views.enabled);

        let values = toml::Value::try_from(ViewsConfig::default()).expect("serialize views");
        let table = values.as_table().expect("views table");
        assert_eq!(table.len(), 9);
        for (field, value) in table {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let handle = ConfigHandle::new(trunk_views_config(temp_dir.path()));
            let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
            let mut candidate_value =
                toml::Value::try_from(candidate.views.clone()).expect("serialize candidate views");
            let changed = match value {
                toml::Value::Boolean(value) => toml::Value::Boolean(!*value),
                toml::Value::Integer(value) => toml::Value::Integer(*value + 1),
                _ => unreachable!("ViewsConfig only contains booleans and integers"),
            };
            candidate_value
                .as_table_mut()
                .expect("candidate views table")
                .insert(field.clone(), changed);
            candidate.views = candidate_value
                .try_into()
                .expect("deserialize candidate views");

            let report = handle.reload(candidate).expect("reload");
            let expected = format!("views.{field}");
            let reported = report
                .applied_fields
                .iter()
                .chain(&report.restart_required_fields)
                .filter(|entry| **entry == expected.as_str())
                .count();
            assert_eq!(reported, 1, "{field}: {report:?}");
            assert_eq!(
                report.applied_fields.len() + report.restart_required_fields.len(),
                1,
                "{field}: {report:?}"
            );
        }

        for (field, configure) in [
            ("views.batch_size", 0_u64),
            ("views.sync_catch_up_commits", 1_001_u64),
        ] {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let handle = ConfigHandle::new(trunk_views_config(temp_dir.path()));
            let before = handle.snapshot().expect("snapshot before reload");
            let mut candidate = before.as_ref().clone();
            if field == "views.batch_size" {
                candidate.views.batch_size = configure;
                candidate.views.sync_catch_up_commits = 0;
            } else {
                candidate.views.batch_size = 1_000;
                candidate.views.sync_catch_up_commits = configure;
            }
            let error = handle
                .reload(candidate)
                .expect_err("invalid views candidate must be rejected");
            assert!(error.to_string().contains(field), "{error}");
            let snapshot = handle.snapshot().expect("snapshot after rejection");
            assert!(Arc::ptr_eq(&before, &snapshot));
        }
    }

    #[test]
    fn projection_writer_toggle_requires_restart_and_preserves_live_snapshot() {
        let temp = tempfile::tempdir().unwrap();
        let mut current = isolated_config(temp.path().join("config"));
        current.mst2.enabled = true;
        current.mst2.publication_enabled = true;
        current.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".into());
        current.mst2.auth_token = Some(crate::config::secret::SecretString::new("test-mst2-token"));
        let handle = ConfigHandle::new(current);
        let before = handle.snapshot().unwrap();
        let mut candidate = before.as_ref().clone();
        candidate.mst2.projection_observation_enabled = true;
        let report = handle.reload(candidate).unwrap();
        assert_eq!(
            report.restart_required_fields,
            vec!["mst2.projection_observation_enabled"]
        );
        assert!(!report.applied());
        assert!(Arc::ptr_eq(&before, &handle.snapshot().unwrap()));
        assert!(
            !handle
                .snapshot()
                .unwrap()
                .mst2
                .projection_observation_enabled
        );
    }

    #[test]
    fn k8s_readiness_log_format_restart_required() -> anyhow::Result<()> {
        let dir = tempfile::tempdir()?;
        let mut config = isolated_config(dir.path().join("config"));
        config.log.format = "text".to_owned();
        let handle = ConfigHandle::new(config);
        let before = handle.snapshot()?;
        let mut candidate = before.as_ref().clone();
        candidate.log.format = "json".to_owned();
        let report = handle.reload(candidate)?;
        assert!(report.requires_restart());
        assert_eq!(report.restart_required_fields, ["log.format"]);
        assert!(!report.applied());
        assert!(Arc::ptr_eq(&before, &handle.snapshot()?));
        assert_eq!(before.log.format, "text");
        Ok(())
    }

    #[test]
    fn k8s_readiness_log_reload_preserves_format() -> anyhow::Result<()> {
        let dir = tempfile::tempdir()?;
        let mut config = isolated_config(dir.path().join("config"));
        config.log = LogConfig {
            format: "json".to_owned(),
            ..LogConfig::default()
        };
        let handle = ConfigHandle::new(config);
        let mut candidate = handle.snapshot()?.as_ref().clone();
        candidate.log.format = "text".to_owned();
        candidate.log.level = "debug".to_owned();
        candidate.log.print_std = false;
        candidate.log.with_ansi = false;
        let report = handle.reload(candidate.clone())?;
        assert_eq!(report.restart_required_fields, ["log.format"]);
        assert_eq!(
            report.applied_fields,
            ["log.level", "log.print_std", "log.with_ansi"]
        );
        let after = handle.snapshot()?;
        assert_eq!(after.log.format, "json");
        assert_eq!(after.log.level, "debug");
        assert!(!after.log.print_std);
        assert!(!after.log.with_ansi);
        let repeated = handle.reload(candidate)?;
        assert!(repeated.requires_restart());
        assert!(!repeated.applied());
        assert!(Arc::ptr_eq(&after, &handle.snapshot()?));
        Ok(())
    }

    #[test]
    fn reload_applies_log_fields_and_preserves_restart_required_database_fields() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.log.level = "info".to_string();
        current.log.print_std = true;
        current.database.db_url = "postgres://localhost:5432/current".to_string();
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.log.level = "debug".to_string();
        candidate.log.print_std = false;
        candidate.database.db_url = "postgres://localhost:5432/restart-required".to_string();

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert_eq!(report.applied_fields, vec!["log.level", "log.print_std"]);
        assert_eq!(report.restart_required_fields, vec!["database.db_url"]);
        assert!(report.applied());
        assert!(report.requires_restart());
        assert_eq!(snapshot.log.level, "debug");
        assert!(!snapshot.log.print_std);
        assert_eq!(
            snapshot.database.db_url,
            "postgres://localhost:5432/current"
        );
    }

    #[test]
    fn k8s_readiness_core_key_path_restart_required() {
        let root = tempfile::tempdir().unwrap();
        for (old, new) in [(None, Some("a")), (Some("a"), Some("b")), (Some("a"), None)] {
            let mut current = isolated_config(root.path());
            current.vault = old.map(|path| crate::config::VaultConfig {
                core_key_path: Some(path.into()),
                ..Default::default()
            });
            let mut next = current.clone();
            next.vault = new.map(|path| crate::config::VaultConfig {
                core_key_path: Some(path.into()),
                ..Default::default()
            });
            let handle = ConfigHandle::new(current.clone());
            let report = handle.reload(next).unwrap();
            assert_eq!(report.restart_required_fields, vec!["vault.core_key_path"]);
            assert!(!report.applied());
            assert_eq!(handle.snapshot().unwrap().vault, current.vault);
        }
    }

    #[test]
    fn k8s_readiness_auto_migrate_restart_required() {
        let root = tempfile::tempdir().unwrap();
        let handle = ConfigHandle::new(isolated_config(root.path()));
        let mut next = handle.snapshot().unwrap().as_ref().clone();
        next.database.auto_migrate = false;
        let report = handle.reload(next).unwrap();
        assert_eq!(
            report.restart_required_fields,
            vec!["database.auto_migrate"]
        );
        assert!(!report.applied());
        assert!(handle.snapshot().unwrap().database.auto_migrate);
    }

    #[test]
    fn reload_reports_restart_required_database_change_without_publishing_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.database.db_url = "postgres://localhost:5432/current".to_string();
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.database.db_url = "postgres://localhost:5432/restart-required".to_string();

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(report.restart_required_fields, vec!["database.db_url"]);
        assert!(!report.applied());
        assert!(report.requires_restart());
        assert_eq!(
            snapshot.database.db_url,
            "postgres://localhost:5432/current"
        );
    }

    #[test]
    fn reload_reports_static_consumer_fields_as_restart_required_without_publishing_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.blame.enable_caching = true;
        let current_object_root = current.object_storage.local.root_dir.clone();
        let current_lfs_path = current.lfs.local.lfs_file_path.clone();
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.monorepo.root_dirs = vec!["third-party".to_string(), "changed-root".to_string()];
        candidate.monorepo.object_format = crate::config::MonoObjectFormat::Sha256;
        candidate.monorepo.push_policy = crate::config::PushPolicy::Trunk;
        candidate.git.push_auth = Some(crate::config::PushAuth::None);
        candidate.git.ssh_receive_pack = Some(false);
        candidate.pack.channel_message_size = 2_000_000;
        candidate.lfs.local.lfs_file_path = temp_dir.path().join("candidate-lfs");
        candidate.blame.enable_caching = false;
        candidate.object_storage.local.root_dir = temp_dir
            .path()
            .join("candidate-objects")
            .to_string_lossy()
            .to_string();
        candidate.object_storage.s3.secret_access_key = "candidate-secret-access-key".to_string();
        candidate.object_storage.gcs.bucket = "candidate-gcs-bucket".to_string();

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        let report_debug = format!("{report:?}");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec![
                "monorepo.root_dirs",
                "monorepo.object_format",
                "monorepo.push_policy",
                "git.push_auth",
                "git.ssh_receive_pack",
                "pack.channel_message_size",
                "lfs.local.lfs_file_path",
                "blame.enable_caching",
                "object_storage.local.root_dir",
                "object_storage.s3.secret_access_key",
                "object_storage.gcs.bucket",
            ]
        );
        assert!(!report.applied());
        assert!(report.requires_restart());
        assert_eq!(snapshot.object_storage.local.root_dir, current_object_root);
        assert_eq!(snapshot.lfs.local.lfs_file_path, current_lfs_path);
        assert_eq!(
            snapshot.monorepo.object_format,
            crate::config::MonoObjectFormat::Sha1
        );
        assert_eq!(
            snapshot.monorepo.push_policy,
            crate::config::PushPolicy::Review
        );
        assert!(!report_debug.contains("candidate-secret-access-key"));
        assert!(!report_debug.contains("candidate-gcs-bucket"));
        assert!(!report_debug.contains("candidate-objects"));
    }

    #[test]
    fn storage_events_restart_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.monorepo.push_policy = PushPolicy::Trunk;
        current.git.push_auth = Some(PushAuth::None);
        current.git.ssh_receive_pack = Some(false);
        current.cedar.enforcement = "off".to_string();
        current.storage_events.enabled = false;
        current.storage_events.installation_id = None;
        current.storage_events.max_in_flight = 16;
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.storage_events.enabled = true;
        candidate.storage_events.installation_id = Some("prod-primary-01".to_string());
        candidate.storage_events.max_in_flight = 8;
        candidate.storage_events.connect_timeout_seconds = 3;
        candidate.storage_events.request_timeout_seconds = 7;
        candidate.storage_events.shutdown_grace_seconds = 1;
        candidate.storage_events.targets = vec![StorageEventsTargetConfig {
            id: "ops-main".to_string(),
            url: "https://events.example.invalid/ingest".to_string(),
            secret_ref: "vault://secret/config/example/storage_events/targets/ops-main/hmac#value"
                .to_string(),
            events: vec!["repo.push".to_string()],
            git_paths: vec!["/team/a".to_string()],
            oci_repositories: Vec::new(),
            lfs_paths: Vec::new(),
            include_unscoped_lfs: false,
        }];

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec![
                "storage_events.enabled",
                "storage_events.installation_id",
                "storage_events.max_in_flight",
                "storage_events.connect_timeout_seconds",
                "storage_events.request_timeout_seconds",
                "storage_events.shutdown_grace_seconds",
                "storage_events.targets",
            ]
        );
        assert!(!report.applied());
        assert!(report.requires_restart());
        assert!(!snapshot.storage_events.enabled);
        assert_eq!(snapshot.storage_events.installation_id, None);
        assert_eq!(snapshot.storage_events.max_in_flight, 16);
        assert_eq!(snapshot.storage_events.connect_timeout_seconds, 2);
        assert_eq!(snapshot.storage_events.request_timeout_seconds, 5);
        assert_eq!(snapshot.storage_events.shutdown_grace_seconds, 5);
        assert!(snapshot.storage_events.targets.is_empty());
    }

    #[test]
    fn github_sync_is_restart_required() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.monorepo.push_policy = PushPolicy::Trunk;
        current.git.push_auth = Some(PushAuth::None);
        current.git.ssh_receive_pack = Some(false);
        current.cedar.enforcement = "off".to_string();
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.github_sync.enabled = true;
        candidate.github_sync.ssh_host = "github.com".to_string();
        candidate.github_sync.ssh_user = "git".to_string();
        candidate.github_sync.ssh_host_key = "ssh-ed25519 AAAA".to_string();
        candidate.github_sync.ssh_key_ref =
            "vault://secret/config/example/github_sync/ssh_key#value".to_string();
        candidate.github_sync.bindings = vec![GithubSyncBinding {
            id: "core".to_string(),
            path: "/project/core".to_string(),
            remote: "example/core".to_string(),
        }];

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec![
                "github_sync.enabled",
                "github_sync.ssh_host",
                "github_sync.ssh_user",
                "github_sync.ssh_host_key",
                "github_sync.ssh_key_ref",
                "github_sync.bindings",
            ]
        );
        assert!(report.requires_restart());
        assert_eq!(snapshot.github_sync, GithubSyncConfig::default());
    }

    #[test]
    fn reload_applies_artifact_gc_runtime_fields() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.artifacts_gc = ArtifactGcConfig {
            enable: true,
            interval_secs: 3600,
            grace_secs: 86_400,
            batch_limit: 100,
        };
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.artifacts_gc = ArtifactGcConfig {
            enable: false,
            interval_secs: 120,
            grace_secs: 600,
            batch_limit: 10,
        };

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert_eq!(
            report.applied_fields,
            vec![
                "artifacts_gc.enable",
                "artifacts_gc.interval_secs",
                "artifacts_gc.grace_secs",
                "artifacts_gc.batch_limit"
            ]
        );
        assert!(report.restart_required_fields.is_empty());
        assert_eq!(
            snapshot.artifacts_gc,
            ArtifactGcConfig {
                enable: false,
                interval_secs: 120,
                grace_secs: 600,
                batch_limit: 10,
            }
        );
    }

    #[test]
    fn reload_reports_artifact_gc_enable_requires_restart_without_publishing_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.artifacts_gc = ArtifactGcConfig {
            enable: false,
            interval_secs: 3600,
            grace_secs: 86_400,
            batch_limit: 100,
        };
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.artifacts_gc = ArtifactGcConfig {
            enable: true,
            interval_secs: 120,
            grace_secs: 600,
            batch_limit: 10,
        };

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec![
                "artifacts_gc.enable",
                "artifacts_gc.interval_secs",
                "artifacts_gc.grace_secs",
                "artifacts_gc.batch_limit"
            ]
        );
        assert_eq!(
            snapshot.artifacts_gc,
            ArtifactGcConfig {
                enable: false,
                interval_secs: 3600,
                grace_secs: 86_400,
                batch_limit: 100,
            }
        );
    }

    #[test]
    fn pub_ep_cfg_reload_requires_restart() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let current = isolated_config(temp_dir.path().join("current"));
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.object_storage.s3.public_endpoint_url = "http://127.0.0.1:29000".to_string();

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec!["object_storage.s3.public_endpoint_url"]
        );
        assert!(snapshot.object_storage.s3.public_endpoint_url.is_empty());
    }

    #[test]
    fn oci_max_upload_chunk_reload_requires_restart() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let current = isolated_config(temp_dir.path().join("current"));
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.oci.max_upload_chunk_bytes = 64 * 1024 * 1024;

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec!["oci.max_upload_chunk_bytes"]
        );
        assert_eq!(
            snapshot.oci.max_upload_chunk_bytes,
            crate::config::DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES
        );
    }

    #[test]
    fn reload_applies_buck_cleanup_runtime_fields() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.buck = Some(BuckConfig {
            enable_session_cleanup: true,
            cleanup_interval: 300,
            completed_retention_days: 7,
            ..Default::default()
        });
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.buck = Some(BuckConfig {
            enable_session_cleanup: false,
            cleanup_interval: 60,
            completed_retention_days: 1,
            ..Default::default()
        });

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        let buck = snapshot.buck.as_ref().expect("buck config");

        assert_eq!(
            report.applied_fields,
            vec![
                "buck.enable_session_cleanup",
                "buck.cleanup_interval",
                "buck.completed_retention_days"
            ]
        );
        assert!(report.restart_required_fields.is_empty());
        assert!(!buck.enable_session_cleanup);
        assert_eq!(buck.cleanup_interval, 60);
        assert_eq!(buck.completed_retention_days, 1);
    }

    #[test]
    fn reload_reports_buck_cleanup_enable_requires_restart_without_publishing_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.buck = Some(BuckConfig {
            enable_session_cleanup: false,
            cleanup_interval: 300,
            completed_retention_days: 7,
            ..Default::default()
        });
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.buck = Some(BuckConfig {
            enable_session_cleanup: true,
            cleanup_interval: 60,
            completed_retention_days: 1,
            ..Default::default()
        });

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        let buck = snapshot.buck.as_ref().expect("buck config");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec![
                "buck.enable_session_cleanup",
                "buck.cleanup_interval",
                "buck.completed_retention_days"
            ]
        );
        assert!(!buck.enable_session_cleanup);
        assert_eq!(buck.cleanup_interval, 300);
        assert_eq!(buck.completed_retention_days, 7);
    }

    #[test]
    fn reload_reports_buck_upload_fields_as_restart_required() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.buck = Some(BuckConfig::default());
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.buck = Some(BuckConfig {
            max_files: 10,
            upload_concurrency_limit: 25,
            ..Default::default()
        });

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        let buck = snapshot.buck.as_ref().expect("buck config");

        assert!(report.applied_fields.is_empty());
        assert_eq!(
            report.restart_required_fields,
            vec!["buck.max_files", "buck.upload_concurrency_limit"]
        );
        assert_eq!(buck.max_files, BuckConfig::default().max_files);
        assert_eq!(
            buck.upload_concurrency_limit,
            BuckConfig::default().upload_concurrency_limit
        );
    }

    #[test]
    fn reload_rejects_invalid_candidate_and_keeps_current_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.log.level = "info".to_string();
        let handle = ConfigHandle::new(current);

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.log.level = "verbose".to_string();

        let err = handle
            .reload(candidate)
            .expect_err("invalid candidate should fail");
        let snapshot = handle.snapshot().expect("snapshot after failed reload");

        assert!(err.to_string().contains("log.level"));
        assert_eq!(snapshot.log.level, "info");
    }

    #[test]
    fn reload_applies_subscribers_before_publishing_snapshot() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.log.level = "info".to_string();
        let handle = ConfigHandle::new(current);
        let handle_for_subscriber = handle.clone();
        let events = Arc::new(Mutex::new(Vec::new()));
        let apply_events = events.clone();
        let rollback_events = events.clone();
        handle
            .subscribe(ConfigReloadSubscriber::new(
                "log",
                move |next, report| {
                    let visible = handle_for_subscriber
                        .snapshot()
                        .expect("subscriber can read old snapshot");
                    apply_events
                        .lock()
                        .expect("events")
                        .push(format!("apply:{}:{}", next.log.level, visible.log.level));
                    assert_eq!(report.applied_fields, vec!["log.level"]);
                    Ok(())
                },
                move |current, _| {
                    rollback_events
                        .lock()
                        .expect("events")
                        .push(format!("rollback:{}", current.log.level));
                    Ok(())
                },
            ))
            .expect("subscribe");

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.log.level = "debug".to_string();

        let report = handle.reload(candidate).expect("reload should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");
        let events = events.lock().expect("events").clone();

        assert_eq!(report.applied_fields, vec!["log.level"]);
        assert_eq!(snapshot.log.level, "debug");
        assert_eq!(events, vec!["apply:debug:info"]);
    }

    #[test]
    fn reload_rolls_back_subscribers_and_keeps_snapshot_when_apply_fails() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let mut current = isolated_config(temp_dir.path().join("current"));
        current.log.level = "info".to_string();
        let handle = ConfigHandle::new(current);
        let events = Arc::new(Mutex::new(Vec::new()));

        let first_apply_events = events.clone();
        let first_rollback_events = events.clone();
        handle
            .subscribe(ConfigReloadSubscriber::new(
                "first",
                move |next, _| {
                    first_apply_events
                        .lock()
                        .expect("events")
                        .push(format!("first apply {}", next.log.level));
                    Ok(())
                },
                move |current, _| {
                    first_rollback_events
                        .lock()
                        .expect("events")
                        .push(format!("first rollback {}", current.log.level));
                    Ok(())
                },
            ))
            .expect("subscribe first");

        let second_apply_events = events.clone();
        let second_rollback_events = events.clone();
        handle
            .subscribe(ConfigReloadSubscriber::new(
                "second",
                move |next, _| {
                    second_apply_events
                        .lock()
                        .expect("events")
                        .push(format!("second apply {}", next.log.level));
                    Err(MegaError::Other("simulated subscriber failure".to_string()))
                },
                move |current, _| {
                    second_rollback_events
                        .lock()
                        .expect("events")
                        .push(format!("second rollback {}", current.log.level));
                    Ok(())
                },
            ))
            .expect("subscribe second");

        let mut candidate = handle.snapshot().expect("snapshot").as_ref().clone();
        candidate.log.level = "debug".to_string();

        let err = handle
            .reload(candidate)
            .expect_err("subscriber failure should fail reload");
        let snapshot = handle.snapshot().expect("snapshot after failed reload");
        let events = events.lock().expect("events").clone();

        assert!(err.to_string().contains("second"));
        assert!(err.to_string().contains("simulated subscriber failure"));
        assert_eq!(snapshot.log.level, "info");
        assert_eq!(
            events,
            vec![
                "first apply debug",
                "second apply debug",
                "second rollback info",
                "first rollback info"
            ]
        );
    }

    #[test]
    fn reload_from_path_uses_profile_candidate_and_keeps_restart_required_fields() {
        let lock = env_lock();
        // Isolate from any ambient MEGA_DATABASE__DB_URL (e.g. set by .env.test):
        // it would override both the base and the profile db_url via the env
        // source layer, so no db_url change would be detected and the
        // restart-required assertion below would see an empty list.
        let _db_url_guard = EnvVarGuard::remove(&lock, "MEGA_DATABASE__DB_URL");
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        let profile_path = temp_dir.path().join("config.prod.toml");
        std::fs::write(&config_path, config_init_template(temp_dir.path())).expect("base config");

        let initial = Config::new(config_path.to_str().expect("utf-8 config path"))
            .expect("base config should load");
        let original_db_url = initial.database.db_url.clone();
        let handle = ConfigHandle::new(initial);

        std::fs::write(
            &profile_path,
            r#"
            [log]
            level = "debug"

            [database]
            db_url = "postgres://localhost:5432/restart-required"
            "#,
        )
        .expect("profile config");

        let report = handle
            .reload_from_path(&config_path, Some(&profile_path))
            .expect("reload from profile should succeed");
        let snapshot = handle.snapshot().expect("snapshot after reload");

        assert_eq!(report.applied_fields, vec!["log.level"]);
        assert_eq!(report.restart_required_fields, vec!["database.db_url"]);
        assert_eq!(snapshot.log.level, "debug");
        assert_eq!(snapshot.database.db_url, original_db_url);
    }

    #[test]
    fn reload_watcher_reloads_when_profile_file_changes() {
        let _lock = env_lock();
        test_runtime().block_on(async {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let config_path = temp_dir.path().join("config.toml");
            let profile_path = temp_dir.path().join("config.prod.toml");
            std::fs::write(&config_path, config_init_template(temp_dir.path()))
                .expect("base config");

            let initial = Config::new(config_path.to_str().expect("utf-8 config path"))
                .expect("base config should load");
            let handle = ConfigHandle::new(initial);
            let mut watcher = ConfigReloadWatcher::new(
                handle.clone(),
                config_path,
                Some(profile_path.clone()),
                Duration::from_secs(60),
            )
            .await
            .expect("watcher");

            assert!(watcher.poll_once().await.expect("unchanged poll").is_none());

            std::fs::write(&profile_path, "[log]\nlevel = \"debug\"\n")
                .expect("profile config update");

            let report = watcher
                .poll_once()
                .await
                .expect("changed poll")
                .expect("reload report");
            let snapshot = handle.snapshot().expect("snapshot after reload");

            assert_eq!(report.applied_fields, vec!["log.level"]);
            assert_eq!(snapshot.log.level, "debug");
        });
    }

    #[test]
    fn reload_watcher_keeps_snapshot_after_invalid_profile_change() {
        let _lock = env_lock();
        test_runtime().block_on(async {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let config_path = temp_dir.path().join("config.toml");
            let profile_path = temp_dir.path().join("config.prod.toml");
            std::fs::write(&config_path, config_init_template(temp_dir.path()))
                .expect("base config");

            let initial = Config::new(config_path.to_str().expect("utf-8 config path"))
                .expect("base config should load");
            let original_level = initial.log.level.clone();
            let handle = ConfigHandle::new(initial);
            let mut watcher = ConfigReloadWatcher::new(
                handle.clone(),
                config_path,
                Some(profile_path.clone()),
                Duration::from_secs(60),
            )
            .await
            .expect("watcher");

            std::fs::write(&profile_path, "[log]\nlevel = \"verbose\"\n")
                .expect("invalid profile config");
            let error = watcher
                .poll_once()
                .await
                .expect_err("invalid config should fail reload");
            let snapshot = handle.snapshot().expect("snapshot after failed reload");

            assert!(error.to_string().contains("log.level"));
            assert_eq!(snapshot.log.level, original_level);

            std::fs::write(&profile_path, "[log]\nlevel = \"debug\"\n")
                .expect("valid profile config");
            let report = watcher
                .poll_once()
                .await
                .expect("fixed config should reload")
                .expect("reload report");
            let snapshot = handle.snapshot().expect("snapshot after fixed reload");

            assert_eq!(report.applied_fields, vec!["log.level"]);
            assert_eq!(snapshot.log.level, "debug");
        });
    }

    #[test]
    fn reload_watcher_run_until_shutdown_stops_cleanly() {
        let _lock = env_lock();
        test_runtime().block_on(async {
            let temp_dir = tempfile::tempdir().expect("temp dir");
            let config_path = temp_dir.path().join("config.toml");
            std::fs::write(&config_path, config_init_template(temp_dir.path()))
                .expect("base config");

            let initial = Config::new(config_path.to_str().expect("utf-8 config path"))
                .expect("base config should load");
            let handle = ConfigHandle::new(initial);
            let watcher =
                ConfigReloadWatcher::new(handle, config_path, None, Duration::from_millis(10))
                    .await
                    .expect("watcher");
            let (shutdown_tx, shutdown_rx) = tokio::sync::watch::channel(false);
            let run = tokio::spawn(watcher.run_until_shutdown(shutdown_rx));

            shutdown_tx.send(true).expect("send shutdown");

            run.await
                .expect("watcher task should join")
                .expect("watcher should stop");
        });
    }

    #[test]
    fn bot_auth_and_cedar_enforcement_are_restart_required_and_isolated_on_reload() {
        let primary_secret = "bot-reload-primary-secret-0123456789abcdef";
        let rotated_secret = "bot-reload-rotated-secret-fedcba9876543210";
        let prev_secret = "bot-reload-previous-secret-1122334455667788";

        let mut initial = isolated_config(std::env::temp_dir().join("mega2-reload-bot-auth"));
        initial.monorepo.push_policy = crate::config::PushPolicy::Review;
        initial.cedar.enforcement = "enforce".to_string();
        initial.bot_auth.enabled = true;
        initial.bot_auth.kid = Some("k1".to_string());
        initial.bot_auth.hmac_secret =
            Some(crate::config::secret::SecretString::new(primary_secret));

        let handle = ConfigHandle::new(initial.clone());

        // 1. All 8 bot_auth fields changed -> all 8 flagged restart-required, snapshot unchanged.
        let mut all_fields_candidate = initial.clone();
        all_fields_candidate.bot_auth.enabled = false;
        all_fields_candidate.bot_auth.issuer = "megaui-v2".to_string();
        all_fields_candidate.bot_auth.audience = "mega2-v2".to_string();
        all_fields_candidate.bot_auth.kid = Some("k2".to_string());
        all_fields_candidate.bot_auth.hmac_secret =
            Some(crate::config::secret::SecretString::new(rotated_secret));
        all_fields_candidate.bot_auth.previous_kid = Some("k1".to_string());
        all_fields_candidate.bot_auth.previous_hmac_secret =
            Some(crate::config::secret::SecretString::new(prev_secret));
        all_fields_candidate.bot_auth.max_skew_secs = 20;
        all_fields_candidate.cedar.enforcement = "shadow".to_string();

        let report = handle
            .reload(all_fields_candidate)
            .expect("valid static-only candidate should produce restart report");
        assert!(!report.applied());
        assert!(report.requires_restart());
        for expected_field in [
            "bot_auth.enabled",
            "bot_auth.issuer",
            "bot_auth.audience",
            "bot_auth.kid",
            "bot_auth.hmac_secret",
            "bot_auth.previous_kid",
            "bot_auth.previous_hmac_secret",
            "bot_auth.max_skew_secs",
            "cedar.enforcement",
        ] {
            assert!(
                report.restart_required_fields.contains(&expected_field),
                "missing restart_required field '{expected_field}': {:?}",
                report.restart_required_fields
            );
        }
        let report_dbg = format!("{report:?}");
        for secret in [primary_secret, rotated_secret, prev_secret] {
            assert!(
                !report_dbg.contains(secret),
                "reload report leaked secret: {report_dbg}"
            );
        }
        let after_static = handle.snapshot().expect("snapshot after static reload");
        assert_eq!(after_static.bot_auth, initial.bot_auth);
        assert_eq!(after_static.cedar.enforcement, "enforce");

        // 2. Invalid candidate (bot_auth.enabled = true with cedar.enforcement != "enforce") rejected.
        for bad_enforcement in ["off", "shadow"] {
            let mut invalid = initial.clone();
            invalid.cedar.enforcement = bad_enforcement.to_string();
            let err = handle
                .reload(invalid)
                .expect_err("bot_auth.enabled=true with non-enforce cedar must fail reload");
            assert!(err.to_string().contains("cedar.enforcement"), "{err}");
            let unchanged = handle.snapshot().expect("snapshot after rejected reload");
            assert_eq!(unchanged.bot_auth, initial.bot_auth);
            assert_eq!(unchanged.cedar.enforcement, "enforce");
        }

        // 3. Mixed hot-field (log.level) + bot_auth disable + cedar downgrade:
        //    hot field applies, restart_required_fields flags both static fields,
        //    and runtime snapshot preserves bot_auth and cedar.enforcement unchanged.
        let mut mixed = initial.clone();
        mixed.log.level = "debug".to_string();
        mixed.bot_auth.enabled = false;
        mixed.cedar.enforcement = "off".to_string();
        let mixed_report = handle
            .reload(mixed)
            .expect("mixed valid reload should apply hot field and flag static fields");
        assert!(mixed_report.applied());
        assert_eq!(mixed_report.applied_fields, vec!["log.level"]);
        assert!(mixed_report.requires_restart());
        assert!(
            mixed_report
                .restart_required_fields
                .contains(&"bot_auth.enabled")
        );
        assert!(
            mixed_report
                .restart_required_fields
                .contains(&"cedar.enforcement")
        );
        let after_mixed = handle.snapshot().expect("snapshot after mixed reload");
        assert_eq!(after_mixed.log.level, "debug");
        assert_eq!(after_mixed.bot_auth, initial.bot_auth);
        assert!(after_mixed.bot_auth.enabled);
        assert_eq!(after_mixed.cedar.enforcement, "enforce");

        let mut bumped = handle.snapshot().unwrap().as_ref().clone();
        bumped.mst2.writer_epoch = 2;
        let epoch_report = handle.reload(bumped).unwrap();
        assert_eq!(
            epoch_report.restart_required_fields,
            vec!["mst2.writer_epoch"]
        );
        assert!(!epoch_report.applied());
        assert_eq!(handle.snapshot().unwrap().mst2.writer_epoch, 1);

        let mut pub_base = handle.snapshot().unwrap().as_ref().clone();
        pub_base.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".into());
        let pub_handle = ConfigHandle::new(pub_base);
        let mut pub_candidate = pub_handle.snapshot().unwrap().as_ref().clone();
        pub_candidate.mst2.publication_enabled = true;
        let pub_report = pub_handle.reload(pub_candidate).unwrap();
        assert_eq!(
            pub_report.restart_required_fields,
            vec!["mst2.publication_enabled"]
        );
        assert!(!pub_report.applied());
        assert!(!pub_handle.snapshot().unwrap().mst2.publication_enabled);
    }
}
