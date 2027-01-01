use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
    path::{Path, PathBuf},
};

use toml::Value;
use url::Url;

use super::{
    ArtifactGcConfig, BOT_AUTH_MAX_SKEW_SECS, BOT_AUTH_MIN_HMAC_SECRET_BYTES, BlameConfig,
    BuckConfig, CI_CHECKS_MIN_HMAC_SECRET_BYTES, CI_CHECKS_MIN_NONCE_RETENTION_SECS, CedarConfig,
    CiChecksConfig, Config, DbConfig, GitConfig, GithubSyncConfig, LFSConfig, LogConfig,
    MonoConfig, MonoObjectFormat, Mst2Config, NotificationConfig, OAuthConfig, OciConfig,
    PackConfig, ParsedCidr, PushAuth, PushPolicy, RedisConfig, TracesConfig, VAULT_AUDIT_SINKS,
    VaultConfig, WEBHOOK_DELIVERY_LEASE_MARGIN_SECS, WEBHOOK_DELIVERY_MAX_MAX_IN_FLIGHT,
    WEBHOOK_DELIVERY_MAX_REDRIVE_AGE_SECS, WEBHOOK_DELIVERY_MAX_TOTAL_DEADLINE_SECS,
    WEBHOOK_DELIVERY_MIN_MAX_IN_FLIGHT, WEBHOOK_DELIVERY_MIN_REDRIVE_AGE_SECS,
    WEBHOOK_DELIVERY_MIN_TOTAL_DEADLINE_SECS, WebhookDeliveryConfig, normalize_token_path,
    secret::{SecretRef, SecretResolver, is_secret_ref_value},
};
use crate::{
    ceres::view::VIEW_URL_RESERVED_NAMES,
    common::{
        errors::MegaError, oci_name::valid_repository_name, utils::canonicalize_mono_ref_path,
    },
    jupiter::utils::converter::INIT_ROOT_RESERVED_NAMES,
};
#[rustfmt::skip]
use crate::orbit_api::factory::{ObjectStorageBackend, ObjectStorageConfig};

const MEGA_ENV_PREFIX: &str = "MEGA_";
const RESERVED_MEGA_ENV_VARS: &[&str] = &[
    "MEGA_CONFIG",
    "MEGA_PROFILE",
    "MEGA_BASE_DIR",
    "MEGA_CACHE_DIR",
    "MEGA_SHUTDOWN_READINESS_DELAY_SECS",
    "MEGA_SNOWFLAKE_DOMAIN",
    "MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER",
    crate::jupiter::utils::id_generator::ENV_WORKER_ID,
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigWarning {
    pub field_path: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileConfigWarning {
    pub source_path: PathBuf,
    pub field_path: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EnvironmentConfigWarning {
    pub variable: String,
    pub field_path: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigSourceOverride {
    pub field_path: String,
    pub source: String,
    pub overridden_source: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigSourceField {
    pub field_path: String,
    pub source: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct ConfigSourceDiagnostics {
    pub file_warnings: Vec<FileConfigWarning>,
    pub environment_warnings: Vec<EnvironmentConfigWarning>,
    pub source_overrides: Vec<ConfigSourceOverride>,
    pub source_fields: Vec<ConfigSourceField>,
}

impl ConfigSourceDiagnostics {
    pub fn is_empty(&self) -> bool {
        self.file_warnings.is_empty()
            && self.environment_warnings.is_empty()
            && self.source_overrides.is_empty()
            && self.source_fields.is_empty()
    }

    pub fn has_warnings(&self) -> bool {
        !self.file_warnings.is_empty() || !self.environment_warnings.is_empty()
    }

    pub fn warning_count(&self) -> usize {
        self.file_warnings.len() + self.environment_warnings.len()
    }

    pub fn emit_warnings(&self) {
        for warning in &self.file_warnings {
            tracing::warn!(
                path = %warning.source_path.display(),
                field = %warning.field_path,
                "{}",
                warning.message
            );
        }

        for warning in &self.environment_warnings {
            tracing::warn!(
                source = "env",
                variable = %warning.variable,
                field = %warning.field_path,
                "{}",
                warning.message
            );
        }
    }
}

impl Config {
    pub fn validate(&self) -> Result<(), MegaError> {
        validate_log_config(&self.log)?;
        validate_database_config(&self.database)?;
        validate_monorepo_config(&self.monorepo)?;
        validate_git_config(&self.git)?;
        validate_pack_config(&self.pack)?;
        validate_blame_config(&self.blame)?;
        validate_lfs_config(&self.lfs)?;
        validate_redis_config(&self.redis)?;
        validate_cedar_config(&self.cedar)?;
        validate_mst2_config(&self.mst2, &self.monorepo.push_policy)?;
        if self.mst2.local_build_receipts
            && (!self.mst2.fixed_build_views
                || !matches!(
                    self.object_storage.storage_type,
                    ObjectStorageBackend::S3Compatible
                ))
        {
            return Err(MegaError::Other(
                "mst2.local_build_receipts requires fixed_build_views and s3compatible storage"
                    .into(),
            ));
        }
        if let Some(buck_config) = &self.buck {
            validate_buck_config(buck_config)?;
        }
        validate_object_storage_config(&self.object_storage)?;
        validate_artifact_gc_config(&self.artifacts_gc)?;
        validate_views_config(self)?;
        if let Some(notification_config) = &self.notification {
            validate_notification_config(notification_config)?;
        }
        if let Some(vault_config) = &self.vault {
            validate_vault_config(vault_config)?;
        }
        if let Some(oauth_config) = &self.oauth {
            validate_oauth_config(oauth_config)?;
        }
        reject_legacy_oauth_environment()?;
        reject_legacy_mail_environment()?;
        validate_trunk_config_surface(self)?;
        validate_storage_events_config(self)?;
        validate_github_sync_config(self)?;
        validate_traces_config(&self.traces)?;
        validate_ci_checks_config(&self.ci_checks)?;
        validate_webhook_delivery_config(&self.webhook_delivery)?;
        validate_bot_auth_config(self)?;
        validate_oci_config(&self.oci)?;

        Ok(())
    }
}

fn validate_oci_config(config: &OciConfig) -> Result<(), MegaError> {
    if config.max_upload_chunk_bytes == 0 {
        return Err(MegaError::Other(
            "oci.max_upload_chunk_bytes must be greater than 0".to_string(),
        ));
    }
    Ok(())
}

fn validate_bot_auth_config(config: &Config) -> Result<(), MegaError> {
    let bot_auth = &config.bot_auth;

    if bot_auth.issuer.trim().is_empty() {
        return Err(MegaError::Other(
            "bot_auth.issuer must not be empty".to_string(),
        ));
    }
    if bot_auth.audience.trim().is_empty() {
        return Err(MegaError::Other(
            "bot_auth.audience must not be empty".to_string(),
        ));
    }
    if bot_auth.max_skew_secs > BOT_AUTH_MAX_SKEW_SECS {
        return Err(MegaError::Other(format!(
            "bot_auth.max_skew_secs must be <= {} seconds, got {}",
            BOT_AUTH_MAX_SKEW_SECS, bot_auth.max_skew_secs
        )));
    }

    if let Some(kid) = bot_auth.kid.as_deref()
        && kid.trim().is_empty()
    {
        return Err(MegaError::Other(
            "bot_auth.kid must not be empty when configured".to_string(),
        ));
    }

    match (&bot_auth.previous_kid, &bot_auth.previous_hmac_secret) {
        (Some(prev_kid), Some(prev_secret)) => {
            let trimmed_prev_kid = prev_kid.trim();
            if trimmed_prev_kid.is_empty() {
                return Err(MegaError::Other(
                    "bot_auth.previous_kid must not be empty when configured".to_string(),
                ));
            }
            let raw = prev_secret.expose_secret();
            if raw.trim().is_empty() || raw.len() < BOT_AUTH_MIN_HMAC_SECRET_BYTES {
                return Err(MegaError::Other(format!(
                    "bot_auth.previous_hmac_secret must be at least {} bytes when configured",
                    BOT_AUTH_MIN_HMAC_SECRET_BYTES
                )));
            }
            if bot_auth.kid.as_deref().map(str::trim) == Some(trimmed_prev_kid) {
                return Err(MegaError::Other(
                    "bot_auth.previous_kid must differ from bot_auth.kid".to_string(),
                ));
            }
        }
        (Some(_), None) | (None, Some(_)) => {
            return Err(MegaError::Other(
                "bot_auth.previous_kid and bot_auth.previous_hmac_secret must be configured together"
                    .to_string(),
            ));
        }
        (None, None) => {}
    }

    if bot_auth.enabled {
        if config.monorepo.push_policy != PushPolicy::Review {
            return Err(MegaError::Other(
                "bot_auth.enabled = true requires monorepo.push_policy = \"review\"".to_string(),
            ));
        }
        if config.cedar.enforcement != "enforce" {
            return Err(MegaError::Other(format!(
                "bot_auth.enabled = true requires cedar.enforcement = \"enforce\", got \"{}\"",
                config.cedar.enforcement
            )));
        }
        if bot_auth
            .kid
            .as_deref()
            .map(str::trim)
            .filter(|k| !k.is_empty())
            .is_none()
        {
            return Err(MegaError::Other(
                "bot_auth.kid is required and must be non-empty when bot_auth.enabled is true"
                    .to_string(),
            ));
        }
        let Some(secret) = bot_auth.hmac_secret.as_ref() else {
            return Err(MegaError::Other(
                "bot_auth.hmac_secret is required when bot_auth.enabled is true".to_string(),
            ));
        };
        let raw = secret.expose_secret();
        if raw.trim().is_empty() || raw.len() < BOT_AUTH_MIN_HMAC_SECRET_BYTES {
            return Err(MegaError::Other(format!(
                "bot_auth.hmac_secret must be at least {} bytes when bot_auth.enabled is true",
                BOT_AUTH_MIN_HMAC_SECRET_BYTES
            )));
        }
    }

    Ok(())
}

fn validate_webhook_delivery_config(config: &WebhookDeliveryConfig) -> Result<(), MegaError> {
    if !(WEBHOOK_DELIVERY_MIN_REDRIVE_AGE_SECS..=WEBHOOK_DELIVERY_MAX_REDRIVE_AGE_SECS)
        .contains(&config.max_redrive_age_secs)
    {
        return Err(MegaError::Other(format!(
            "webhook_delivery.max_redrive_age_secs must be in [{}, {}] seconds, got {}",
            WEBHOOK_DELIVERY_MIN_REDRIVE_AGE_SECS,
            WEBHOOK_DELIVERY_MAX_REDRIVE_AGE_SECS,
            config.max_redrive_age_secs
        )));
    }
    if !(WEBHOOK_DELIVERY_MIN_TOTAL_DEADLINE_SECS..=WEBHOOK_DELIVERY_MAX_TOTAL_DEADLINE_SECS)
        .contains(&config.total_deadline_secs)
    {
        return Err(MegaError::Other(format!(
            "webhook_delivery.total_deadline_secs must be in [{}, {}] seconds, got {}",
            WEBHOOK_DELIVERY_MIN_TOTAL_DEADLINE_SECS,
            WEBHOOK_DELIVERY_MAX_TOTAL_DEADLINE_SECS,
            config.total_deadline_secs
        )));
    }
    let min_lease_secs = config
        .total_deadline_secs
        .saturating_add(WEBHOOK_DELIVERY_LEASE_MARGIN_SECS);
    if config.outbox_lease_secs < min_lease_secs {
        return Err(MegaError::Other(format!(
            "webhook_delivery.outbox_lease_secs ({}) must be >= total_deadline_secs + {} ({})",
            config.outbox_lease_secs, WEBHOOK_DELIVERY_LEASE_MARGIN_SECS, min_lease_secs
        )));
    }
    if !(WEBHOOK_DELIVERY_MIN_MAX_IN_FLIGHT..=WEBHOOK_DELIVERY_MAX_MAX_IN_FLIGHT)
        .contains(&config.max_in_flight)
    {
        return Err(MegaError::Other(format!(
            "webhook_delivery.max_in_flight must be in [{}, {}], got {}",
            WEBHOOK_DELIVERY_MIN_MAX_IN_FLIGHT,
            WEBHOOK_DELIVERY_MAX_MAX_IN_FLIGHT,
            config.max_in_flight
        )));
    }
    for raw_cidr in &config.allowed_private_cidrs {
        let parsed = ParsedCidr::parse(raw_cidr)?;
        if parsed.is_wildcard() {
            return Err(MegaError::Other(format!(
                "webhook_delivery.allowed_private_cidrs must not contain wildcard CIDR '{raw_cidr}'"
            )));
        }
        if parsed.overlaps_link_local_metadata() {
            return Err(MegaError::Other(format!(
                "webhook_delivery.allowed_private_cidrs must not overlap cloud metadata range 169.254.0.0/16: '{raw_cidr}'"
            )));
        }
    }
    Ok(())
}

fn validate_ci_checks_config(config: &CiChecksConfig) -> Result<(), MegaError> {
    if config.nonce_retention_secs < CI_CHECKS_MIN_NONCE_RETENTION_SECS {
        return Err(MegaError::Other(format!(
            "ci_checks.nonce_retention_secs must be >= {} seconds (7 days), got {}",
            CI_CHECKS_MIN_NONCE_RETENTION_SECS, config.nonce_retention_secs
        )));
    }
    if config.max_skew_secs == 0 {
        return Err(MegaError::Other(
            "ci_checks.max_skew_secs must be >= 1 second".to_string(),
        ));
    }
    if config.enabled {
        let Some(secret) = config.hmac_secret.as_ref() else {
            return Err(MegaError::Other(
                "ci_checks.hmac_secret is required when ci_checks.enabled is true".to_string(),
            ));
        };
        let raw = secret.expose_secret();
        if raw.trim().is_empty() || raw.len() < CI_CHECKS_MIN_HMAC_SECRET_BYTES {
            return Err(MegaError::Other(format!(
                "ci_checks.hmac_secret must be at least {} bytes when ci_checks.enabled is true",
                CI_CHECKS_MIN_HMAC_SECRET_BYTES
            )));
        }
    }
    Ok(())
}

fn validate_traces_config(config: &TracesConfig) -> Result<(), MegaError> {
    if config
        .scope
        .as_deref()
        .is_some_and(|scope| scope.trim().is_empty())
    {
        return Err(MegaError::Other(
            "traces.scope must not be empty when configured".to_string(),
        ));
    }
    match config.server_id.as_deref() {
        Some(server_id) if !server_id.is_empty() => parse_traces_server_id(server_id),
        _ if !config.enabled => Ok(()),
        _ => Err(MegaError::Other(
            "traces.server_id is required when traces.enabled is true".to_string(),
        )),
    }
}

fn parse_traces_server_id(server_id: &str) -> Result<(), MegaError> {
    let parsed = uuid::Uuid::parse_str(server_id).map_err(|_| {
        MegaError::Other("traces.server_id must be a valid non-nil UUID".to_string())
    })?;
    if parsed.is_nil() {
        return Err(MegaError::Other(
            "traces.server_id must be a valid non-nil UUID".to_string(),
        ));
    }
    Ok(())
}

fn validate_mst2_config(config: &Mst2Config, push_policy: &PushPolicy) -> Result<(), MegaError> {
    if config.fixed_build_views
        && (!config.enabled || config.publication_enabled || config.auth_token.is_none())
    {
        return Err(MegaError::Other(
            "mst2.fixed_build_views requires MST/2, a service token and publication_enabled=false"
                .into(),
        ));
    }
    if config.fixed_build_views {
        // ScorpioFS expects a canonical, nonnegative signed-64-bit counter
        // on both the initial resolve and subsequent lease renewals.
        let epoch = &config.authorization_epoch;
        if !epoch
            .parse::<i64>()
            .is_ok_and(|n| n >= 0 && n.to_string() == *epoch)
        {
            return Err(MegaError::Other(
                "mst2.fixed_build_views requires a canonical mst2.authorization_epoch".into(),
            ));
        }
    }
    if !(1..Mst2Config::DATA_STREAMS).contains(&config.hydrate_reserved_streams) {
        return Err(MegaError::Other(
            "mst2.hydrate_reserved_streams must reserve 1..7 of the eight data streams".into(),
        ));
    }
    if config.prefetch_streams > Mst2Config::MAX_PREFETCH_STREAMS {
        return Err(MegaError::Other(
            "mst2.prefetch_streams must be 0..4".into(),
        ));
    }
    if config.authorization_epoch.trim().is_empty() {
        return Err(MegaError::Other(
            "mst2.authorization_epoch must not be empty".into(),
        ));
    }
    if config
        .frame_cache_dir
        .as_ref()
        .is_some_and(|dir| dir.as_os_str().is_empty())
    {
        return Err(MegaError::Other(
            "mst2.frame_cache_dir must not be empty".into(),
        ));
    }
    if config.writer_epoch == 0 || i64::try_from(config.writer_epoch).is_err() {
        return Err(MegaError::Other(
            "mst2.writer_epoch must be a positive 64-bit signed integer (>= 1)".into(),
        ));
    }
    if config.max_retention_bytes == Some(0) {
        return Err(MegaError::Other(
            "mst2.max_retention_bytes must be positive when set; omit it for no limit".into(),
        ));
    }
    if config.reclamation_mode == crate::config::Mst2ReclamationMode::DerivedAndSharedGit
        && (!config.enabled || !config.publication_enabled)
    {
        return Err(MegaError::Other(
            "mst2.reclamation_mode = \"derived_and_shared_git\" requires mst2.enabled and \
             mst2.publication_enabled: shared Git reclamation only consults durable leases and prepares"
                .into(),
        ));
    }
    if config.projection_observation_enabled && (!config.enabled || !config.publication_enabled) {
        return Err(MegaError::Other(
            "mst2.projection_observation_enabled requires mst2.enabled and mst2.publication_enabled".into(),
        ));
    }
    if config.enabled || config.publication_enabled {
        let instance_uuid = config.instance_uuid.as_deref().ok_or_else(|| {
            MegaError::Other(
                "mst2.instance_uuid is required when mst2.enabled or mst2.publication_enabled is true"
                    .to_string(),
            )
        })?;
        let instance_uuid = uuid::Uuid::parse_str(instance_uuid).map_err(|_| {
            MegaError::Other("mst2.instance_uuid must be a valid non-nil UUID".to_string())
        })?;
        if instance_uuid.is_nil() {
            return Err(MegaError::Other(
                "mst2.instance_uuid must be a valid non-nil UUID".to_string(),
            ));
        }
    }
    if !config.enabled {
        return Ok(());
    }
    if *push_policy == PushPolicy::Review && config.auth_token.is_none() {
        return Err(MegaError::Other(
            "mst2.auth_token is required when mst2.enabled is true in review mode".to_string(),
        ));
    }
    if config
        .auth_token
        .as_ref()
        .is_some_and(|token| token.expose_secret().trim().is_empty())
    {
        return Err(MegaError::Other(
            "mst2.auth_token must not be empty when configured and mst2.enabled is true"
                .to_string(),
        ));
    }
    Ok(())
}

/// Validate `[oauth]` settings: website API base URL, session cookie names, and
/// each CORS origin must be a browser Origin of the form `scheme://host[:port]`
/// (http/https, no path/query/fragment) that also parses as an HTTP header value
/// — i.e. exactly what the server's `CorsLayer` accepts at runtime, so a
/// configured origin can never pass validation yet be silently dropped by the
/// CORS layer.
pub(crate) fn validate_oauth_config(config: &OAuthConfig) -> Result<(), MegaError> {
    if config
        .internal_admin_token
        .as_ref()
        .is_some_and(|token| token.expose_secret().chars().count() < 32)
    {
        return Err(MegaError::Other(
            "oauth.internal_admin_token must be at least 32 characters".to_owned(),
        ));
    }
    validate_oauth_website_api_base_url(config)?;
    validate_oauth_session_cookie_names(config)?;
    for origin in &config.allowed_cors_origins {
        validate_cors_origin(origin)?;
    }
    Ok(())
}

/// Fail-closed guard for `service http`: requires `[oauth]` with a non-empty
/// `website_api_base_url`.
pub fn require_oauth_for_http_service(config: &Config) -> Result<(), MegaError> {
    if config.git.storage_only() {
        return Ok(());
    }
    let oauth = config.oauth.as_ref().ok_or_else(|| {
        MegaError::Other(
            "service http requires [oauth] with oauth.website_api_base_url (see docs/refactoring/website-auth.md)".to_string(),
        )
    })?;
    validate_oauth_website_api_base_url(oauth)
}

fn validate_oauth_website_api_base_url(config: &OAuthConfig) -> Result<(), MegaError> {
    let value = config.website_api_base_url.trim();
    if value.is_empty() {
        return Err(MegaError::Other(
            "oauth.website_api_base_url must not be empty (required for website session introspection; see docs/refactoring/website-auth.md)".to_string(),
        ));
    }
    let parsed = Url::parse(value).map_err(|e| {
        MegaError::Other(format!(
            "oauth.website_api_base_url `{value}` is not a valid URL: {e}"
        ))
    })?;
    if parsed.scheme() != "http" && parsed.scheme() != "https" {
        return Err(MegaError::Other(format!(
            "oauth.website_api_base_url `{value}` must use the http or https scheme"
        )));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(MegaError::Other(format!(
            "oauth.website_api_base_url `{value}` must not contain userinfo (use scheme://host[:port])"
        )));
    }
    match parsed.host() {
        Some(url::Host::Domain("")) => {
            return Err(MegaError::Other(format!(
                "oauth.website_api_base_url `{value}` must include a non-empty host"
            )));
        }
        Some(_) => {}
        None => {
            return Err(MegaError::Other(format!(
                "oauth.website_api_base_url `{value}` must include a host (use scheme://host[:port])"
            )));
        }
    }
    let path_ok = parsed.path().is_empty() || parsed.path() == "/";
    if !path_ok || parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(MegaError::Other(format!(
            "oauth.website_api_base_url `{value}` must not contain a path, query, or fragment (use scheme://host[:port])"
        )));
    }
    Ok(())
}

/// Hard-reject removed Campsite/Tinyship oauth env overrides (AU-02). Unknown
/// `MEGA_*` vars otherwise only warn unless `--deny-warnings`; these three must
/// fail ordinary `config validate` / startup validation.
fn reject_legacy_oauth_environment() -> Result<(), MegaError> {
    const LEGACY: &[&str] = &[
        "MEGA_OAUTH__CAMPSITE_API_DOMAIN",
        "MEGA_OAUTH__TINYSHIP_API_DOMAIN",
        "MEGA_OAUTH__API_STORE_BACKEND",
    ];
    for variable in LEGACY {
        if std::env::var_os(variable).is_some() {
            return Err(MegaError::Other(format!(
                "{variable} is removed; use MEGA_OAUTH__WEBSITE_API_BASE_URL (see docs/refactoring/website-auth.md)"
            )));
        }
    }
    Ok(())
}

/// Hard-reject removed SMTP `[mail]` env overrides (MN-03). Unknown `MEGA_*`
/// vars otherwise only warn unless `--deny-warnings`; any `MEGA_MAIL__*` must
/// fail ordinary `config validate` / config load / startup.
pub(crate) fn reject_legacy_mail_environment() -> Result<(), MegaError> {
    const PREFIX: &str = "MEGA_MAIL__";
    let mut found: Vec<String> = std::env::vars_os()
        .filter_map(|(key, _)| {
            let key = key.to_string_lossy();
            if key.starts_with(PREFIX) {
                Some(key.into_owned())
            } else {
                None
            }
        })
        .collect();
    found.sort();
    if let Some(variable) = found.first() {
        return Err(MegaError::Other(format!(
            "{variable} is removed; product email is delivered via website (see docs/refactoring/website-mail.md). Unset all MEGA_MAIL__* variables"
        )));
    }
    Ok(())
}

fn validate_oauth_session_cookie_names(config: &OAuthConfig) -> Result<(), MegaError> {
    if config.session_cookie_names.is_empty() {
        return Err(MegaError::Other(
            "oauth.session_cookie_names must not be empty".to_string(),
        ));
    }
    for (index, name) in config.session_cookie_names.iter().enumerate() {
        if name.trim().is_empty() {
            return Err(MegaError::Other(format!(
                "oauth.session_cookie_names[{index}] must not be empty"
            )));
        }
        if name.chars().any(|c| c.is_control()) {
            return Err(MegaError::Other(format!(
                "oauth.session_cookie_names[{index}] must not contain control characters"
            )));
        }
    }
    Ok(())
}

fn validate_cors_origin(origin: &str) -> Result<(), MegaError> {
    if origin.trim().is_empty() {
        return Err(MegaError::Other(
            "oauth.allowed_cors_origins must not contain empty entries".to_string(),
        ));
    }
    // A real Origin cannot contain whitespace (HTTP header values technically
    // permit spaces/tabs, so reject them explicitly).
    if origin.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(MegaError::Other(format!(
            "oauth.allowed_cors_origins entry `{origin}` must not contain whitespace or control characters"
        )));
    }
    // Must be usable as the `Access-Control-Allow-Origin` header value the CORS
    // layer builds at runtime (`HeaderValue::from_str`), which rejects non-ASCII.
    if http::HeaderValue::from_str(origin).is_err() {
        return Err(MegaError::Other(format!(
            "oauth.allowed_cors_origins entry `{origin}` is not a valid HTTP header value"
        )));
    }
    // Must be a `scheme://host[:port]` origin: http/https, no path/query/fragment.
    let Some((scheme, rest)) = origin.split_once("://") else {
        return Err(MegaError::Other(format!(
            "oauth.allowed_cors_origins entry `{origin}` must be a scheme://host origin"
        )));
    };
    if scheme != "http" && scheme != "https" {
        return Err(MegaError::Other(format!(
            "oauth.allowed_cors_origins entry `{origin}` must use the http or https scheme"
        )));
    }
    if rest.is_empty() || rest.contains(['/', '?', '#']) {
        return Err(MegaError::Other(format!(
            "oauth.allowed_cors_origins entry `{origin}` must not contain a path, query, or fragment (use scheme://host[:port])"
        )));
    }
    Ok(())
}

pub(super) fn validate_core_key_path(path: Option<&std::path::Path>) -> Result<(), &'static str> {
    if path.is_some_and(|p| p.as_os_str().to_string_lossy().trim().is_empty()) {
        return Err("vault.core_key_path must not be blank");
    }
    Ok(())
}

/// Validate `[vault]` settings (docs/vault.md stage H): the audit sink must be a
/// supported value, and a `file` sink requires a non-empty `file_path`.
pub(crate) fn validate_vault_config(config: &VaultConfig) -> Result<(), MegaError> {
    validate_core_key_path(config.core_key_path.as_deref())
        .map_err(|message| MegaError::Other(message.to_owned()))?;
    let audit = &config.audit;
    if !VAULT_AUDIT_SINKS.contains(&audit.sink.as_str()) {
        return Err(MegaError::Other(format!(
            "vault.audit.sink `{}` is not supported; expected one of {:?}",
            audit.sink, VAULT_AUDIT_SINKS
        )));
    }
    if audit.sink == "file"
        && audit
            .file_path
            .as_ref()
            .map(|path| path.as_os_str().is_empty())
            .unwrap_or(true)
    {
        return Err(MegaError::Other(
            "vault.audit.file_path is required (and must be non-empty) when vault.audit.sink is \"file\""
                .to_string(),
        ));
    }
    Ok(())
}

pub(crate) fn validate_notification_config(config: &NotificationConfig) -> Result<(), MegaError> {
    if let Some(webhook) = &config.webhook
        && webhook.enabled
    {
        if webhook.url.trim().is_empty() {
            return Err(MegaError::Other(
                "notification.webhook.url must not be empty when notification.webhook.enabled is true".to_string(),
            ));
        }
        if let Some(secret_ref) = &webhook.token_ref {
            validate_config_secret_ref(
                "notification.webhook.token_ref",
                secret_ref,
                "notification/webhook/token",
            )?;
        }
    }

    Ok(())
}

/// Validate that a config-managed `SecretRef` lives under the expected
/// `config/<profile>/<suffix>` namespace for notification channel credentials.
/// The SecretRef value is never logged.
pub(crate) fn validate_config_secret_ref(
    field_path: &str,
    secret_ref: &SecretRef,
    suffix: &str,
) -> Result<(), MegaError> {
    if is_config_secret_under(secret_ref.secret_name(), suffix) {
        return Ok(());
    }

    Err(MegaError::Other(format!(
        "{field_path} must use a vault SecretRef under vault://secret/config/<profile>/{suffix}#<field>; value is redacted"
    )))
}

/// True when `secret_name` is exactly `config/<profile>/<suffix>` with a single
/// non-empty `<profile>` segment (no extra path components between `config/` and
/// the suffix), so a ref cannot point at an unrelated nested vault path.
fn is_config_secret_under(secret_name: &str, suffix: &str) -> bool {
    let Some(rest) = secret_name.strip_prefix("config/") else {
        return false;
    };
    let trimmed_suffix = format!("/{suffix}");
    let Some(profile) = rest.strip_suffix(&trimmed_suffix) else {
        return false;
    };

    // Exactly one profile segment: non-empty and containing no further '/'.
    !profile.is_empty() && !profile.contains('/')
}

pub(crate) fn validate_log_format(format: &str) -> Result<(), MegaError> {
    match format {
        "text" | "json" => Ok(()),
        _ => Err(MegaError::Other(
            "log.format must be text or json".to_owned(),
        )),
    }
}

pub(crate) fn validate_log_config(log_config: &LogConfig) -> Result<(), MegaError> {
    validate_log_format(&log_config.format)?;
    match log_config.level.to_ascii_lowercase().as_str() {
        "trace" | "debug" | "info" | "warn" | "error" => Ok(()),
        level => Err(MegaError::Other(format!(
            "log.level must be one of trace, debug, info, warn, error; got '{level}'"
        ))),
    }
}

pub(crate) fn validate_database_config(db_config: &DbConfig) -> Result<(), MegaError> {
    if db_config.db_type != "postgres" {
        return Err(MegaError::Other(format!(
            "database.db_type must be 'postgres', got '{}'",
            db_config.db_type
        )));
    }

    if db_config.max_connection == 0 {
        return Err(MegaError::Other(
            "database.max_connection must be greater than 0".to_string(),
        ));
    }
    if db_config.min_connection > db_config.max_connection {
        return Err(MegaError::Other(format!(
            "database.min_connection must be less than or equal to database.max_connection; got {} > {}",
            db_config.min_connection, db_config.max_connection
        )));
    }
    if db_config.acquire_timeout == 0 {
        return Err(MegaError::Other(
            "database.acquire_timeout must be greater than 0".to_string(),
        ));
    }
    if db_config.connect_timeout == 0 {
        return Err(MegaError::Other(
            "database.connect_timeout must be greater than 0".to_string(),
        ));
    }

    let url = Url::parse(&db_config.db_url)
        .map_err(|e| MegaError::Other(format!("database.db_url must be a valid URL: {e}")))?;
    match url.scheme() {
        "postgres" | "postgresql" => Ok(()),
        scheme => Err(MegaError::Other(format!(
            "database.db_url scheme must be 'postgres' or 'postgresql', got '{scheme}'"
        ))),
    }
}

pub(crate) fn validate_monorepo_config(mono_config: &MonoConfig) -> Result<(), MegaError> {
    mono_config.object_hash_kind()?;
    require_non_empty_path("monorepo.import_dir", &mono_config.import_dir)?;
    if mono_config.root_dirs.is_empty() {
        return Err(MegaError::Other(
            "monorepo.root_dirs must contain at least one root directory".to_string(),
        ));
    }
    require_non_empty_list_entries("monorepo.root_dirs", &mono_config.root_dirs)?;
    validate_monorepo_path_shape(&mono_config.root_dirs, &mono_config.import_dir)?;
    require_non_empty_list_entries("monorepo.admin", &mono_config.admin)?;

    // ADR-UN-06 ⑤: the anonymous fallback principal is a reserved literal; it
    // must not be occupied by a real admin name (collision would let an
    // anonymous request inherit admin privileges).
    if mono_config
        .admin
        .iter()
        .any(|name| name == "User::\"__anonymous__\"")
    {
        return Err(MegaError::Other(
            "monorepo.admin must not contain the reserved anonymous principal User::\"__anonymous__\"".to_string(),
        ));
    }

    if mono_config.rename.similarity_threshold > 100 {
        return Err(MegaError::Other(format!(
            "monorepo.rename.similarity_threshold must be between 0 and 100; got {}",
            mono_config.rename.similarity_threshold
        )));
    }

    if mono_config.max_push_commits == 0 {
        return Err(MegaError::Other(
            "monorepo.max_push_commits must be greater than 0".to_string(),
        ));
    }

    Ok(())
}

/// Shape of the path-policy settings (plan-20260923 ADR-FU-04): every
/// `root_dirs` entry becomes a root tree item name verbatim (next to the
/// entries `init_trees` reserves), and `import_dir` must live under one of
/// those roots so ImportRepo attach never creates a new top-level tree.
fn validate_monorepo_path_shape(root_dirs: &[String], import_dir: &Path) -> Result<(), MegaError> {
    let mut seen = BTreeSet::new();
    for (index, name) in root_dirs.iter().enumerate() {
        let field = format!("monorepo.root_dirs[{index}]");
        if name.contains(['/', '\\', '\0']) || name == "." || name == ".." {
            return Err(MegaError::Other(format!(
                "{field} must be a single path component (no '/', '\\', NUL, '.' or '..'); got {name:?}"
            )));
        }
        if name.trim() != name {
            return Err(MegaError::Other(format!(
                "{field} must not have leading or trailing whitespace; got {name:?}"
            )));
        }
        if INIT_ROOT_RESERVED_NAMES.contains(&name.as_str())
            || VIEW_URL_RESERVED_NAMES.contains(&name.as_str())
            || name.eq_ignore_ascii_case(".git")
        {
            return Err(MegaError::Other(format!(
                "{field} {name:?} is reserved for the root tree"
            )));
        }
        if !seen.insert(name.as_str()) {
            return Err(MegaError::Other(format!("{field} {name:?} is duplicated")));
        }
    }

    let field = "monorepo.import_dir";
    let Some(import_dir) = import_dir.to_str() else {
        return Err(MegaError::Other(format!("{field} must be valid UTF-8")));
    };
    if import_dir.contains(['\\', '\0']) {
        return Err(MegaError::Other(format!(
            "{field} must not contain '\\' or NUL; got {import_dir:?}"
        )));
    }
    let canonical = canonicalize_mono_ref_path(import_dir).ok();
    if import_dir == "/" || canonical.as_deref() != Some(import_dir) {
        return Err(MegaError::Other(format!(
            "{field} must be a canonical absolute non-root path such as \"/third-party\"; got {import_dir:?}"
        )));
    }
    let first = import_dir[1..].split('/').next().unwrap_or_default();
    if VIEW_URL_RESERVED_NAMES.contains(&first) {
        return Err(MegaError::Other(format!(
            "{field} first component {first:?} is reserved for view URLs"
        )));
    }
    if !root_dirs.iter().any(|name| name == first) {
        return Err(MegaError::Other(format!(
            "{field} first component {first:?} must be listed in monorepo.root_dirs"
        )));
    }

    Ok(())
}

pub(crate) fn validate_git_config(git: &GitConfig) -> Result<(), MegaError> {
    let mut names = BTreeSet::new();
    for (idx, token) in git.push_tokens.iter().enumerate() {
        let field = format!("git.push_tokens[{idx}]");
        if token.name.trim().is_empty() {
            return Err(MegaError::Other(format!("{field}.name must not be empty")));
        }
        if !names.insert(token.name.as_str()) {
            return Err(MegaError::Other(format!(
                "{field}.name {:?} is duplicated",
                token.name
            )));
        }
        if token.token.trim().is_empty() {
            return Err(MegaError::Other(format!("{field}.token must not be empty")));
        }
        if is_secret_ref_value(&token.token) {
            let field_token = format!("{field}.token");
            let secret_ref = parse_secret_ref_for_field(&field_token, &token.token)?;
            validate_config_secret_ref(
                &field_token,
                &secret_ref,
                &format!("git/push_tokens/{}", token.name),
            )?;
        }
        if let Some(paths) = &token.paths {
            for path in paths {
                validate_token_auth_path(&format!("{field}.paths"), path)?;
            }
        }
    }
    if git.push_auth == Some(PushAuth::Token) && git.push_tokens.is_empty() {
        return Err(MegaError::Other(
            "git.push_auth=token requires at least one [[git.push_tokens]] entry".to_string(),
        ));
    }
    Ok(())
}

fn validate_token_auth_path(field_path: &str, path: &str) -> Result<(), MegaError> {
    if path.trim().is_empty() {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain an empty path"
        )));
    }
    if path.contains("//") {
        return Err(MegaError::Other(format!(
            "{field_path} {path:?} must not contain empty path components"
        )));
    }
    let normalized = normalize_token_path(path);
    if !path.trim().starts_with('/') {
        return Err(MegaError::Other(format!(
            "{field_path} {path:?} must start with '/' (component-boundary prefix)"
        )));
    }
    if path.trim().ends_with('/') && normalized != "/" {
        return Err(MegaError::Other(format!(
            "{field_path} {path:?} must not have a trailing slash"
        )));
    }
    Ok(())
}

/// Fail-closed checks ①④⑤ (no DB). ②③⑥ run at HTTP start.
pub(crate) fn validate_trunk_config_surface(config: &Config) -> Result<(), MegaError> {
    if config.monorepo.push_policy == PushPolicy::Trunk && config.cedar.enforcement != "off" {
        return Err(MegaError::Other(format!(
            "push_policy=trunk requires cedar.enforcement=\"off\" (got {:?}); trunk has no Cedar authorization gate",
            config.cedar.enforcement
        )));
    }
    match &config.git.push_auth {
        Some(auth) if config.monorepo.push_policy != PushPolicy::Trunk => {
            return Err(MegaError::Other(format!(
                "git.push_auth=\"{}\" requires monorepo.push_policy=\"trunk\"",
                auth.as_str()
            )));
        }
        None if config.monorepo.push_policy == PushPolicy::Trunk => {
            return Err(MegaError::Other(
                "push_policy=trunk requires an explicit git.push_auth of \"token\" or \"none\""
                    .to_string(),
            ));
        }
        _ => {}
    }
    if config.git.storage_only() && config.git.ssh_receive_pack != Some(false) {
        return Err(MegaError::Other(
            "git.push_auth requires git.ssh_receive_pack=false (SSH receive-pack must be explicitly disabled for storage-only)".to_string(),
        ));
    }
    Ok(())
}

pub(crate) fn validate_storage_events_config(config: &Config) -> Result<(), MegaError> {
    let events = &config.storage_events;
    if events.enabled && !config.git.storage_only() {
        return Err(MegaError::Other(
            "[storage_events] enabled=true requires git.push_auth (storage-only); \
             the committed-write emitter is only available in storage-only deployments"
                .to_string(),
        ));
    }

    match events.installation_id.as_deref() {
        Some(id) if !is_storage_events_ascii_id(id, 1, 64) => {
            return Err(MegaError::Other(
                "[storage_events] installation_id must be 1..64 ASCII [A-Za-z0-9_-]".to_string(),
            ));
        }
        None if events.enabled => {
            return Err(MegaError::Other(
                "[storage_events] enabled=true requires installation_id".to_string(),
            ));
        }
        _ => {}
    }

    let mut seen_ids = std::collections::BTreeSet::new();
    for (index, target) in events.targets.iter().enumerate() {
        if !is_storage_events_ascii_id(&target.id, 1, 32) {
            return Err(MegaError::Other(
                "[[storage_events.targets]] id must be 1..32 ASCII [A-Za-z0-9_-]".to_string(),
            ));
        }
        if !seen_ids.insert(target.id.as_str()) {
            return Err(MegaError::Other(format!(
                "[[storage_events.targets]] id {:?} is duplicated",
                target.id
            )));
        }
        if target.events.is_empty() {
            return Err(MegaError::Other(
                "[[storage_events.targets]] events must be a non-empty list".to_string(),
            ));
        }
        if target.events.len() > 7 {
            return Err(MegaError::Other(
                "[[storage_events.targets]] events must contain at most 7 literals".to_string(),
            ));
        }
        let mut seen_events = std::collections::BTreeSet::new();
        for event in &target.events {
            if !is_storage_events_event_literal(event) {
                return Err(MegaError::Other(format!(
                    "[[storage_events.targets]] events contains unknown literal {event:?}"
                )));
            }
            if !seen_events.insert(event.as_str()) {
                return Err(MegaError::Other(format!(
                    "[[storage_events.targets]] events contains duplicate {event:?}"
                )));
            }
        }
        validate_storage_events_target_url(&target.url)?;
        // WH-11: the SecretRef shape and the per-target namespace are enforced
        // in both enabled and disabled modes (string-level only; vault
        // resolution happens at service startup). The ref value is never
        // printed: both helpers redact it.
        let secret_field = format!("storage_events.targets[{index}].secret_ref");
        let secret_ref = parse_secret_ref_for_field(&secret_field, &target.secret_ref)?;
        validate_config_secret_ref(
            &secret_field,
            &secret_ref,
            &format!("storage_events/targets/{}/hmac", target.id),
        )?;
        validate_storage_events_filter_list("git_paths", &target.git_paths, FilterKind::Path)?;
        validate_storage_events_filter_list("lfs_paths", &target.lfs_paths, FilterKind::Path)?;
        validate_storage_events_filter_list(
            "oci_repositories",
            &target.oci_repositories,
            FilterKind::OciRepository,
        )?;
    }
    if events.targets.len() > 16 {
        return Err(MegaError::Other(
            "[storage_events] targets must contain at most 16 entries".to_string(),
        ));
    }
    if !(1..=64).contains(&events.max_in_flight) {
        return Err(MegaError::Other(
            "[storage_events] max_in_flight must be 1..=64".to_string(),
        ));
    }

    if !(1..=5).contains(&events.connect_timeout_seconds) {
        return Err(MegaError::Other(
            "[storage_events] connect_timeout_seconds must be 1..=5".to_string(),
        ));
    }
    if !(1..=10).contains(&events.request_timeout_seconds) {
        return Err(MegaError::Other(
            "[storage_events] request_timeout_seconds must be 1..=10".to_string(),
        ));
    }
    // ADR-WH-03 bounds the drain: an unbounded grace would let shutdown park
    // on in-flight sends instead of aborting them. `0` is legal (abort at
    // once); the upper bound is the contract.
    if !(0..=10).contains(&events.shutdown_grace_seconds) {
        return Err(MegaError::Other(
            "[storage_events] shutdown_grace_seconds must be 0..=10".to_string(),
        ));
    }
    Ok(())
}

/// Global fail-closed gates for `[github_sync]` (plan-20260916 GS-04).
/// `ssh_key_ref` is parsed and namespace-checked whenever it is non-empty,
/// including `enabled=false`. Vault values are never resolved here (GS-05).
pub(crate) fn validate_github_sync_config(config: &Config) -> Result<(), MegaError> {
    validate_github_sync_config_inner(config, None)
}

fn validate_github_sync_config_inner(
    config: &Config,
    resolver: Option<&dyn SecretResolver>,
) -> Result<(), MegaError> {
    let sync = &config.github_sync;
    const FIELD: &str = "github_sync.ssh_key_ref";
    const SUFFIX: &str = "github_sync/ssh_key";
    validate_github_sync_deadlines(sync)?;

    if !sync.ssh_key_ref.is_empty() {
        let secret_ref = parse_secret_ref_for_field(FIELD, &sync.ssh_key_ref)?;
        validate_config_secret_ref(FIELD, &secret_ref, SUFFIX)?;
    }
    // AC-8: a resolver may be supplied by tests. Config validate never
    // reads the vault value (GS-05).
    let _do_not_resolve = resolver;

    if !sync.enabled {
        validate_github_sync_bindings(config)?;
        return validate_github_sync_operator_tokens(config);
    }

    if config.git.push_auth.is_none() {
        return Err(MegaError::Other(
            "[github_sync] enabled=true requires git.push_auth (storage-only)".to_string(),
        ));
    }
    if sync.bindings.is_empty() {
        return Err(MegaError::Other(
            "[github_sync] enabled=true requires a non-empty bindings list".to_string(),
        ));
    }
    if config.monorepo.object_format != crate::config::MonoObjectFormat::Sha1 {
        return Err(MegaError::Other(
            "[github_sync] enabled=true requires monorepo.object_format=\"sha1\"".to_string(),
        ));
    }
    if sync.ssh_host_key.trim().is_empty() {
        return Err(MegaError::Other(
            "[github_sync] enabled=true requires ssh_host_key".to_string(),
        ));
    }
    if sync.ssh_key_ref.is_empty() {
        return Err(MegaError::Other(
            "[github_sync] enabled=true requires ssh_key_ref".to_string(),
        ));
    }

    validate_github_sync_bindings(config)?;
    validate_github_sync_operator_tokens(config)
}

fn validate_github_sync_deadlines(sync: &GithubSyncConfig) -> Result<(), MegaError> {
    for (name, value) in [
        ("advertise_timeout_seconds", sync.advertise_timeout_seconds),
        ("send_timeout_seconds", sync.send_timeout_seconds),
        ("report_timeout_seconds", sync.report_timeout_seconds),
        ("exit_timeout_seconds", sync.exit_timeout_seconds),
    ] {
        if value == 0 {
            return Err(MegaError::Other(format!(
                "[github_sync] {name} must be > 0"
            )));
        }
    }
    if sync.diagnostic_budget_bytes < crate::config::MIN_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES {
        return Err(MegaError::Other(format!(
            "[github_sync] diagnostic_budget_bytes must be >= {}",
            crate::config::MIN_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES
        )));
    }
    if !(crate::config::MIN_GITHUB_SYNC_POLL_INTERVAL_SECONDS
        ..=crate::config::MAX_GITHUB_SYNC_POLL_INTERVAL_SECONDS)
        .contains(&sync.poll_interval_seconds)
    {
        return Err(MegaError::Other(format!(
            "[github_sync] poll_interval_seconds must be {}..={}",
            crate::config::MIN_GITHUB_SYNC_POLL_INTERVAL_SECONDS,
            crate::config::MAX_GITHUB_SYNC_POLL_INTERVAL_SECONDS
        )));
    }
    Ok(())
}

fn github_sync_path_components(path: &str) -> Vec<&str> {
    path.split('/')
        .filter(|component| !component.is_empty())
        .collect()
}

fn github_sync_normalized_components(path: &str) -> Vec<&str> {
    let mut components = Vec::new();
    for component in path.split('/').filter(|component| !component.is_empty()) {
        if component == "." {
            continue;
        }
        if component == ".." {
            components.pop();
            continue;
        }
        components.push(component);
    }
    components
}

fn github_sync_path_is_under(path: &str, ancestor: &str) -> bool {
    let path_components = github_sync_path_components(path);
    let ancestor_components = github_sync_path_components(ancestor);
    path_components.starts_with(ancestor_components.as_slice())
        && path_components.len() > ancestor_components.len()
}

fn github_sync_path_is_under_or_equal_normalized(path: &str, ancestor: &str) -> bool {
    let path_components = github_sync_path_components(path);
    let ancestor_components = github_sync_normalized_components(ancestor);
    path_components.starts_with(ancestor_components.as_slice())
        && path_components.len() >= ancestor_components.len()
}

fn github_sync_canonical_abs_path(path: &str) -> bool {
    path.starts_with('/')
        && !path.ends_with('/')
        && !path.contains("//")
        && path
            .split('/')
            .skip(1)
            .all(|component| !component.is_empty() && component != "." && component != "..")
}

fn github_sync_binding_id_ok(id: &str) -> bool {
    (1..=32).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn github_sync_remote_segment_ok(segment: &str) -> bool {
    if segment == "." || segment == ".." {
        return false;
    }
    let mut bytes = segment.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    if !(first.is_ascii_alphanumeric() || first == b'_' || first == b'-') {
        return false;
    }
    bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn github_sync_binding_remote_ok(remote: &str) -> bool {
    let mut parts = remote.split('/');
    match (parts.next(), parts.next(), parts.next()) {
        (Some(owner), Some(repo), None) => {
            github_sync_remote_segment_ok(owner) && github_sync_remote_segment_ok(repo)
        }
        _ => false,
    }
}

fn github_sync_unique_field<'a>(
    seen: &mut BTreeMap<&'a str, usize>,
    value: &'a str,
    index: usize,
    field: &str,
) -> Result<(), MegaError> {
    if let Some(&first) = seen.get(value) {
        return Err(MegaError::Other(format!(
            "[github_sync] bindings[{first}].{field} and bindings[{index}].{field} are not unique"
        )));
    }
    seen.insert(value, index);
    Ok(())
}

fn validate_github_sync_bindings(config: &Config) -> Result<(), MegaError> {
    let import_dir = config.monorepo.import_dir.to_string_lossy();
    let mut seen_ids = BTreeMap::new();
    let mut seen_paths = BTreeMap::new();
    let mut seen_remotes = BTreeMap::new();

    for (offset, binding) in config.github_sync.bindings.iter().enumerate() {
        let index = offset + 1;
        if !github_sync_binding_id_ok(&binding.id) {
            return Err(MegaError::Other(format!(
                "[github_sync] bindings[{index}].id must be 1..32 [A-Za-z0-9_-] characters"
            )));
        }
        github_sync_unique_field(&mut seen_ids, &binding.id, index, "id")?;

        if !github_sync_canonical_abs_path(&binding.path) {
            return Err(MegaError::Other(format!(
                "[github_sync] bindings[{index}].path must be a canonical absolute path"
            )));
        }
        if !github_sync_path_is_under(&binding.path, "/project") {
            return Err(MegaError::Other(format!(
                "[github_sync] bindings[{index}].path must be under /project (component boundary)"
            )));
        }
        if github_sync_path_is_under_or_equal_normalized(&binding.path, import_dir.as_ref()) {
            return Err(MegaError::Other(format!(
                "[github_sync] bindings[{index}].path must not be under monorepo.import_dir"
            )));
        }
        github_sync_unique_field(&mut seen_paths, &binding.path, index, "path")?;

        if !github_sync_binding_remote_ok(&binding.remote) {
            return Err(MegaError::Other(format!(
                "[github_sync] bindings[{index}].remote must be <owner>/<repo>"
            )));
        }
        github_sync_unique_field(&mut seen_remotes, &binding.remote, index, "remote")?;
    }

    Ok(())
}

/// Validate `[[github_sync.operator_tokens]]` (`OX-29` AC-1..AC-5).
///
/// Rejects:
/// - empty/whitespace or duplicate `name` (AC-1);
/// - empty/whitespace `token` secret (AC-2);
/// - unknown binding ID not in `github_sync.bindings` and not `"*"` (AC-3);
/// - unknown action outside `status | abort | cursor_reset | force` (AC-4).
///
/// Never includes raw token secret values in any error message (`OX-75` AC-3).
fn validate_github_sync_operator_tokens(config: &Config) -> Result<(), MegaError> {
    let known_binding_ids: BTreeSet<&str> = config
        .github_sync
        .bindings
        .iter()
        .map(|b| b.id.as_str())
        .collect();
    let mut seen_names: BTreeMap<&str, usize> = BTreeMap::new();

    for (offset, tok) in config.github_sync.operator_tokens.iter().enumerate() {
        let index = offset + 1;
        let name = tok.name.trim();
        if name.is_empty() {
            return Err(MegaError::Other(format!(
                "[github_sync] operator_tokens[{index}].name must not be empty"
            )));
        }
        if let Some(first_index) = seen_names.insert(name, index) {
            return Err(MegaError::Other(format!(
                "[github_sync] operator_tokens[{index}].name '{name}' duplicates \
                 operator_tokens[{first_index}].name"
            )));
        }
        if tok.token.trim().is_empty() {
            return Err(MegaError::Other(format!(
                "[github_sync] operator_tokens[{index}] ('{name}').token must not be empty"
            )));
        }
        for (b_idx, binding_id) in tok.bindings.iter().enumerate() {
            let b_num = b_idx + 1;
            if binding_id != "*" && !known_binding_ids.contains(binding_id.as_str()) {
                return Err(MegaError::Other(format!(
                    "[github_sync] operator_tokens[{index}] ('{name}').bindings[{b_num}] \
                     references unknown binding id '{binding_id}'"
                )));
            }
        }
        for (a_idx, action) in tok.actions.iter().enumerate() {
            let a_num = a_idx + 1;
            if crate::config::GithubSyncOperatorAction::parse(action).is_none() {
                return Err(MegaError::Other(format!(
                    "[github_sync] operator_tokens[{index}] ('{name}').actions[{a_num}] \
                     has unknown action '{action}' (allowed: status, abort, cursor_reset, force)"
                )));
            }
        }
    }

    Ok(())
}

pub(crate) fn validate_storage_events_target_url(raw: &str) -> Result<(), MegaError> {
    let url = url::Url::parse(raw).map_err(|err| {
        MegaError::Other(format!(
            "[[storage_events.targets]] url is not a valid URL ({err})"
        ))
    })?;
    if url.scheme() != "https" {
        return Err(MegaError::Other(
            "[[storage_events.targets]] url must use https".to_string(),
        ));
    }
    if !url.username().is_empty() || url.password().is_some() {
        return Err(MegaError::Other(
            "[[storage_events.targets]] url must not contain userinfo".to_string(),
        ));
    }
    if url.query().is_some() {
        return Err(MegaError::Other(
            "[[storage_events.targets]] url must not contain a query".to_string(),
        ));
    }
    if url.fragment().is_some() {
        return Err(MegaError::Other(
            "[[storage_events.targets]] url must not contain a fragment".to_string(),
        ));
    }
    if url.host_str().is_none() {
        return Err(MegaError::Other(
            "[[storage_events.targets]] url must include a host".to_string(),
        ));
    }
    Ok(())
}

const STORAGE_EVENTS_EVENT_LITERALS: &[&str] = &[
    "repo.push",
    "oci.manifest.published",
    "lfs.object.uploaded",
    "lfs.media.finalized",
    "github_sync.state_changed",
];

fn is_storage_events_event_literal(value: &str) -> bool {
    STORAGE_EVENTS_EVENT_LITERALS.contains(&value)
}

/// Per-source shape of a target's filter entries (ADR-WH-01): each source
/// matches on its own dimension, so each dimension validates its own entry
/// form. Count and byte-size limits are shared.
#[derive(Clone, Copy)]
enum FilterKind {
    /// Absolute canonical repository path (`git_paths`, `lfs_paths`).
    Path,
    /// Canonical distribution `remoteName` (`oci_repositories`).
    OciRepository,
}

fn validate_storage_events_filter_list(
    field: &str,
    items: &[String],
    kind: FilterKind,
) -> Result<(), MegaError> {
    if items.len() > 64 {
        return Err(MegaError::Other(format!(
            "[[storage_events.targets]] {field} must contain at most 64 items"
        )));
    }
    for item in items {
        if item.is_empty() || item.len() > 256 {
            return Err(MegaError::Other(format!(
                "[[storage_events.targets]] {field} items must be 1..=256 bytes"
            )));
        }
        match kind {
            FilterKind::Path => {
                validate_storage_events_canonical_path(item).map_err(|_| {
                    MegaError::Other(format!(
                        "[[storage_events.targets]] {field} contains a non-canonical path"
                    ))
                })?;
            }
            // A name the `/v2` router would reject can never match an inbound
            // repository, so it is a dead subscription rather than a loose
            // filter. Same rule as inbound, no case folding.
            FilterKind::OciRepository => {
                if !valid_repository_name(item) {
                    return Err(MegaError::Other(format!(
                        "[[storage_events.targets]] {field} contains an invalid OCI repository name"
                    )));
                }
            }
        }
    }
    Ok(())
}

pub(crate) fn validate_storage_events_canonical_path(path: &str) -> Result<(), MegaError> {
    if path == "/" {
        return Ok(());
    }
    if path.is_empty()
        || !path.starts_with('/')
        || path.ends_with('/')
        || path.contains('\\')
        || path.contains("//")
        || path.contains('\0')
        || path.contains('?')
        || path.contains('#')
        || path.contains('%')
        || path != path.trim()
        || path.bytes().any(|b| b < 0x20)
    {
        return Err(MegaError::Other(
            "storage_events path is not canonical".to_string(),
        ));
    }
    for component in path[1..].split('/') {
        if component.is_empty() || component == "." || component == ".." {
            return Err(MegaError::Other(
                "storage_events path is not canonical".to_string(),
            ));
        }
    }
    Ok(())
}

fn is_storage_events_ascii_id(value: &str, min: usize, max: usize) -> bool {
    let len = value.len();
    (min..=max).contains(&len)
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Validate `[cedar]` settings (ADR-UN-01): `enforcement` must be one of
/// `off` | `shadow` | `enforce`.
pub(crate) fn validate_cedar_config(cedar_config: &CedarConfig) -> Result<(), MegaError> {
    match cedar_config.enforcement.as_str() {
        "off" | "shadow" | "enforce" => Ok(()),
        other => Err(MegaError::Other(format!(
            "cedar.enforcement must be one of \"off\" | \"shadow\" | \"enforce\"; got {other:?}"
        ))),
    }
}

pub(crate) fn validate_pack_config(pack_config: &PackConfig) -> Result<(), MegaError> {
    validate_size_string(
        "pack.pack_decode_mem_size",
        &pack_config.pack_decode_mem_size,
    )?;
    validate_size_string(
        "pack.pack_decode_disk_size",
        &pack_config.pack_decode_disk_size,
    )?;
    require_non_empty_path(
        "pack.pack_decode_cache_path",
        &pack_config.pack_decode_cache_path,
    )?;
    if pack_config.channel_message_size == 0 {
        return Err(MegaError::Other(
            "pack.channel_message_size must be greater than 0".to_string(),
        ));
    }

    Ok(())
}

pub(crate) fn validate_blame_config(blame_config: &BlameConfig) -> Result<(), MegaError> {
    if blame_config.max_lines_threshold == 0 {
        return Err(MegaError::Other(
            "blame.max_lines_threshold must be greater than 0".to_string(),
        ));
    }
    validate_size_string("blame.max_size_threshold", &blame_config.max_size_threshold)?;
    if blame_config.default_chunk_size == 0 {
        return Err(MegaError::Other(
            "blame.default_chunk_size must be greater than 0".to_string(),
        ));
    }
    if blame_config.max_commits_in_memory == 0 {
        return Err(MegaError::Other(
            "blame.max_commits_in_memory must be greater than 0".to_string(),
        ));
    }

    Ok(())
}

pub(crate) fn validate_lfs_config(lfs_config: &LFSConfig) -> Result<(), MegaError> {
    require_non_empty_path("lfs.local.lfs_file_path", &lfs_config.local.lfs_file_path)?;
    require_non_empty("lfs.ssh.http_url", &lfs_config.ssh.http_url)?;
    validate_http_url("lfs.ssh.http_url", &lfs_config.ssh.http_url)
}

pub(crate) fn validate_redis_config(redis_config: &RedisConfig) -> Result<(), MegaError> {
    require_non_empty("redis.url", &redis_config.url)?;
    let trimmed = redis_config.url.trim_start();
    if is_secret_ref_value(trimmed) {
        let secret_ref = parse_secret_ref_for_field("redis.url", trimmed)?;
        validate_config_secret_ref("redis.url", &secret_ref, "redis/url")?;
        return Ok(());
    }
    validate_redis_url_literal("redis.url", &redis_config.url)
}

/// Validate that a resolved `redis.url` value is a literal `redis://` / `rediss://`
/// URL. This is used after a `vault://` SecretRef has been resolved so that a
/// malformed or accidentally nested SecretRef value fails with a redacted,
/// diagnostic error before reaching the Redis client.
pub(crate) fn validate_redis_url_literal(field_path: &str, url: &str) -> Result<(), MegaError> {
    let parsed = Url::parse(url)
        .map_err(|_| MegaError::Other(format!("{field_path} must be a valid URL")))?;
    match parsed.scheme() {
        "redis" | "rediss" => Ok(()),
        _ => Err(MegaError::Other(format!(
            "{field_path} scheme must be 'redis' or 'rediss'"
        ))),
    }
}

pub(crate) fn validate_buck_config(buck_config: &BuckConfig) -> Result<(), MegaError> {
    buck_config
        .validate()
        .map_err(|e| MegaError::Other(format!("Invalid Buck configuration: {e}")))
}

pub(crate) fn validate_object_storage_config(
    object_storage: &ObjectStorageConfig,
) -> Result<(), MegaError> {
    match object_storage.storage_type {
        ObjectStorageBackend::Local => require_non_empty(
            "object_storage.local.root_dir",
            &object_storage.local.root_dir,
        ),
        ObjectStorageBackend::S3 => validate_s3_config(object_storage, false),
        ObjectStorageBackend::S3Compatible => validate_s3_config(object_storage, true),
        ObjectStorageBackend::Gcs => {
            require_non_empty("object_storage.gcs.bucket", &object_storage.gcs.bucket)
        }
    }
}

fn validate_s3_config(
    object_storage: &ObjectStorageConfig,
    require_endpoint: bool,
) -> Result<(), MegaError> {
    let s3 = &object_storage.s3;
    require_non_empty("object_storage.s3.region", &s3.region)?;
    require_non_empty("object_storage.s3.bucket", &s3.bucket)?;
    require_non_empty("object_storage.s3.access_key_id", &s3.access_key_id)?;
    require_non_empty("object_storage.s3.secret_access_key", &s3.secret_access_key)?;
    validate_object_storage_secret_ref(
        "object_storage.s3.access_key_id",
        &s3.access_key_id,
        "object_storage/access_key_id",
    )?;
    validate_object_storage_secret_ref(
        "object_storage.s3.secret_access_key",
        &s3.secret_access_key,
        "object_storage/secret_access_key",
    )?;

    if require_endpoint {
        require_non_empty("object_storage.s3.endpoint_url", &s3.endpoint_url)?;
        validate_http_url("object_storage.s3.endpoint_url", &s3.endpoint_url)?;
    }
    if !s3.public_endpoint_url.is_empty() {
        validate_origin_url(
            "object_storage.s3.public_endpoint_url",
            &s3.public_endpoint_url,
        )?;
    }

    Ok(())
}

/// Validate that an object-storage credential field is either a literal value or
/// a well-formed `vault://` SecretRef under the required namespace. Literal
/// values are passed through unchanged; vault refs are validated for format and
/// namespace so that `config validate` aligns with the runtime resolution path
/// (`context::resolve_object_storage_secrets`).
fn validate_object_storage_secret_ref(
    field_path: &str,
    value: &str,
    suffix: &str,
) -> Result<(), MegaError> {
    let trimmed = value.trim_start();
    if !trimmed.starts_with("vault://") {
        return Ok(());
    }

    let secret_ref = parse_secret_ref_for_field(field_path, trimmed)?;
    validate_config_secret_ref(field_path, &secret_ref, suffix)
}

/// Parse a `vault://` SecretRef and prefix parse failures with `field_path` so
/// `config validate` diagnostics name the offending setting (e.g. `redis.url`).
pub(crate) fn parse_secret_ref_for_field(
    field_path: &str,
    value: &str,
) -> Result<SecretRef, MegaError> {
    SecretRef::parse(value).map_err(|err| match err {
        MegaError::Other(msg) => MegaError::Other(format!("{field_path}: {msg}")),
        other => other,
    })
}

pub(crate) fn validate_artifact_gc_config(
    artifact_gc_config: &ArtifactGcConfig,
) -> Result<(), MegaError> {
    if artifact_gc_config.interval_secs == 0 {
        return Err(MegaError::Other(
            "artifacts_gc.interval_secs must be greater than 0".to_string(),
        ));
    }
    if artifact_gc_config.batch_limit == 0 {
        return Err(MegaError::Other(
            "artifacts_gc.batch_limit must be greater than 0".to_string(),
        ));
    }

    Ok(())
}

pub(crate) fn validate_views_config(config: &Config) -> Result<(), MegaError> {
    let views = &config.views;

    if views.worker_interval_secs == 0 {
        return Err(MegaError::Other(
            "views.worker_interval_secs must be greater than 0".to_string(),
        ));
    }
    if !(1..=10_000).contains(&views.batch_size) {
        return Err(MegaError::Other(
            "views.batch_size must be between 1 and 10000".to_string(),
        ));
    }
    if !(1..=100_000).contains(&views.max_append_walk) {
        return Err(MegaError::Other(
            "views.max_append_walk must be between 1 and 100000".to_string(),
        ));
    }
    if views.sync_catch_up_commits > views.batch_size {
        return Err(MegaError::Other(
            "views.sync_catch_up_commits must not exceed views.batch_size".to_string(),
        ));
    }
    if views.max_filters == 0 {
        return Err(MegaError::Other(
            "views.max_filters must be greater than 0".to_string(),
        ));
    }
    if views.max_concurrent_cold_starts == 0 {
        return Err(MegaError::Other(
            "views.max_concurrent_cold_starts must be greater than 0".to_string(),
        ));
    }
    if views.register_rate_per_token == 0 {
        return Err(MegaError::Other(
            "views.register_rate_per_token must be greater than 0".to_string(),
        ));
    }
    if views.enabled
        && (config.monorepo.push_policy != PushPolicy::Trunk
            || config.monorepo.object_format != MonoObjectFormat::Sha1)
    {
        return Err(MegaError::Other(
            "[views] enabled=true requires monorepo.push_policy = \"trunk\" and monorepo.object_format = \"sha1\""
                .to_string(),
        ));
    }

    Ok(())
}

fn validate_size_string(field_path: &str, value: &str) -> Result<(), MegaError> {
    let bytes = PackConfig::get_size_from_str(value, || Ok(8 * 1024 * 1024 * 1024))
        .map_err(|e| MegaError::Other(format!("{field_path} must be a valid size: {e}")))?;
    if bytes == 0 {
        return Err(MegaError::Other(format!(
            "{field_path} must be greater than 0"
        )));
    }

    Ok(())
}

fn require_non_empty(field_path: &str, value: &str) -> Result<(), MegaError> {
    if value.trim().is_empty() {
        return Err(MegaError::Other(format!("{field_path} must not be empty")));
    }

    Ok(())
}

fn require_non_empty_list_entries(field_path: &str, values: &[String]) -> Result<(), MegaError> {
    for (index, value) in values.iter().enumerate() {
        if value.trim().is_empty() {
            return Err(MegaError::Other(format!(
                "{field_path}[{index}] must not be empty"
            )));
        }
    }

    Ok(())
}

fn require_non_empty_path(field_path: &str, value: &Path) -> Result<(), MegaError> {
    if value.as_os_str().is_empty() {
        return Err(MegaError::Other(format!("{field_path} must not be empty")));
    }

    Ok(())
}

/// An http(s) origin: scheme, host and optional port only. Userinfo (even an
/// empty `@`), a query, a fragment, whitespace and any path other than `/` are
/// rejected on the raw value, before URL parsing can normalize them away, so
/// the value can be used as a presigning endpoint without leaking credentials
/// or changing the signed path.
fn validate_origin_url(field_path: &str, value: &str) -> Result<(), MegaError> {
    validate_http_url(field_path, value)?;
    let url = Url::parse(value)
        .map_err(|e| MegaError::Other(format!("{field_path} must be a valid URL: {e}")))?;
    if url.host_str().is_none_or(str::is_empty) {
        return Err(MegaError::Other(format!(
            "{field_path} must include a host"
        )));
    }
    if value.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain whitespace or control characters"
        )));
    }
    let Some(rest) = ["http://", "https://"].into_iter().find_map(|prefix| {
        value
            .get(..prefix.len())
            .filter(|head| head.eq_ignore_ascii_case(prefix))
            .map(|_| &value[prefix.len()..])
    }) else {
        return Err(MegaError::Other(format!(
            "{field_path} must start with http:// or https://"
        )));
    };
    let (authority, tail) = rest.split_at(rest.find(['/', '\\', '?', '#']).unwrap_or(rest.len()));
    if authority.contains('@') {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain credentials"
        )));
    }
    if tail.contains('?') {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain a query"
        )));
    }
    if tail.contains('#') {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain a fragment"
        )));
    }
    if !matches!(tail, "" | "/") {
        return Err(MegaError::Other(format!(
            "{field_path} must not contain a path"
        )));
    }
    Ok(())
}

fn validate_http_url(field_path: &str, value: &str) -> Result<(), MegaError> {
    let url = Url::parse(value)
        .map_err(|e| MegaError::Other(format!("{field_path} must be a valid URL: {e}")))?;
    match url.scheme() {
        "http" | "https" => Ok(()),
        scheme => Err(MegaError::Other(format!(
            "{field_path} scheme must be 'http' or 'https', got '{scheme}'"
        ))),
    }
}

pub fn warn_known_unconsumed_file_fields(path: &Path) -> Result<(), MegaError> {
    ConfigSourceDiagnostics {
        file_warnings: known_unconsumed_file_fields(path)?,
        ..Default::default()
    }
    .emit_warnings();

    Ok(())
}

pub fn known_unconsumed_file_fields(path: &Path) -> Result<Vec<FileConfigWarning>, MegaError> {
    let value = read_toml_config_file(path)?;
    Ok(known_unconsumed_file_fields_from_value(path, &value))
}

pub fn warn_unconsumed_environment_fields() {
    ConfigSourceDiagnostics {
        environment_warnings: unconsumed_environment_fields_from_keys(
            std::env::vars_os().map(|(key, _)| key),
        ),
        ..Default::default()
    }
    .emit_warnings();
}

pub fn collect_source_diagnostics(
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
) -> Result<ConfigSourceDiagnostics, MegaError> {
    collect_source_diagnostics_from_keys(
        config_path,
        config_profile_path,
        std::env::vars_os().map(|(key, _)| key),
    )
}

pub fn collect_source_diagnostics_from_keys<I, K>(
    config_path: Option<&Path>,
    config_profile_path: Option<&Path>,
    env_keys: I,
) -> Result<ConfigSourceDiagnostics, MegaError>
where
    I: IntoIterator<Item = K>,
    K: AsRef<OsStr>,
{
    let base_value = if let Some(config_path) = config_path {
        Some((
            config_path.to_path_buf(),
            read_toml_config_file(config_path)?,
        ))
    } else {
        None
    };
    let profile_value = if let Some(config_profile_path) = config_profile_path {
        Some((
            config_profile_path.to_path_buf(),
            read_toml_config_file(config_profile_path)?,
        ))
    } else {
        None
    };

    let mut file_warnings = Vec::new();
    if let Some((path, value)) = &base_value {
        file_warnings.extend(known_unconsumed_file_fields_from_value(path, value));
    }
    if let Some((path, value)) = &profile_value {
        file_warnings.extend(known_unconsumed_file_fields_from_value(path, value));
    }

    let env_field_paths = environment_field_paths_from_keys(env_keys);

    Ok(ConfigSourceDiagnostics {
        file_warnings,
        environment_warnings: unconsumed_environment_fields_from_paths(&env_field_paths),
        source_overrides: source_overrides(&base_value, &profile_value, &env_field_paths),
        source_fields: source_fields(&base_value, &profile_value, &env_field_paths),
    })
}

fn read_toml_config_file(path: &Path) -> Result<Value, MegaError> {
    let content = std::fs::read_to_string(path)?;
    toml::from_str::<Value>(&content).map_err(|e| {
        MegaError::Other(format!(
            "failed to parse {} for config diagnostics: {e}",
            path.display()
        ))
    })
}

fn known_unconsumed_file_fields_from_value(path: &Path, value: &Value) -> Vec<FileConfigWarning> {
    known_unconsumed_fields(value)
        .into_iter()
        .map(|warning| FileConfigWarning {
            source_path: path.to_path_buf(),
            field_path: warning.field_path,
            message: warning.message,
        })
        .collect()
}

pub(crate) fn known_unconsumed_fields(value: &Value) -> Vec<ConfigWarning> {
    let mut warnings = Vec::new();

    warnings.extend(unknown_fields(value));

    warnings
}

/// Reject any field that is not in the `known_fields` whitelist, returning a
/// hard error instead of a warning. This is the strict counterpart to
/// `unknown_fields` and is applied during config loading so that typos and
/// obsolete keys fail fast instead of being silently dropped by serde.
///
/// `[oauth]` is a recognized section (`OAuthConfig`) with strongly-typed keys;
/// unknown keys under the section fail like any other section.
/// The legacy `[agent_capture]` section was removed with the Capture HTTP
/// surface. It must not be silently ignored: a config that still carries it
/// (or its environment override) is rejected with the replacement guidance.
pub fn reject_removed_agent_capture_section(value: &Value) -> Result<(), MegaError> {
    if value
        .as_table()
        .is_some_and(|table| table.contains_key("agent_capture"))
    {
        return Err(MegaError::Other(
            "the [agent_capture] section was removed: legacy Capture HTTP ingestion is retired; \
             upload agent history through scoped traces Git (refs/libra/traces) and query it \
             through /api/v1/traces"
                .to_string(),
        ));
    }
    Ok(())
}

/// The removed section must not be injectable through `MEGA_AGENT_CAPTURE__*`
/// environment keys on any load path.
pub(crate) fn reject_legacy_agent_capture_environment() -> Result<(), MegaError> {
    const PREFIX: &str = "MEGA_AGENT_CAPTURE__";
    let mut found: Vec<String> = std::env::vars_os()
        .filter_map(|(key, _)| {
            let key = key.to_string_lossy();
            key.starts_with(PREFIX).then(|| key.into_owned())
        })
        .collect();
    found.sort();
    if let Some(first) = found.first() {
        return Err(MegaError::Other(format!(
            "{first} targets the removed [agent_capture] section; legacy Capture ingestion is \
             retired, use scoped traces Git and /api/v1/traces"
        )));
    }
    Ok(())
}

pub fn reject_unknown_fields(value: &Value) -> Result<(), MegaError> {
    let mut errors = Vec::new();

    if let Some(table) = value.as_table() {
        collect_unknown_field_errors("", "", table, &mut errors);
    }

    if errors.is_empty() {
        Ok(())
    } else {
        Err(MegaError::Other(format!(
            "config contains unrecognized fields: {}",
            errors.join("; ")
        )))
    }
}

fn collect_unknown_field_errors(
    schema_path: &str,
    display_path: &str,
    table: &toml::Table,
    errors: &mut Vec<String>,
) {
    let Some(allowed_fields) = known_fields(schema_path) else {
        return;
    };

    for (field, value) in table {
        let schema_field_path = join_field_path(schema_path, field);
        let display_field_path = join_field_path(display_path, field);

        if !allowed_fields.contains(&field.as_str()) {
            errors.push(format!("{display_field_path} is not recognized by Config"));
            continue;
        }

        if known_fields(&schema_field_path).is_some() {
            match value {
                Value::Table(child_table) => collect_unknown_field_errors(
                    &schema_field_path,
                    &display_field_path,
                    child_table,
                    errors,
                ),
                Value::Array(items) => {
                    for (index, item) in items.iter().enumerate() {
                        if let Some(item_table) = item.as_table() {
                            collect_unknown_field_errors(
                                &schema_field_path,
                                &format!("{display_field_path}[{index}]"),
                                item_table,
                                errors,
                            );
                        }
                    }
                }
                _ => {}
            }
        }
    }
}

pub(crate) fn unconsumed_environment_fields_from_keys<I, K>(
    keys: I,
) -> Vec<EnvironmentConfigWarning>
where
    I: IntoIterator<Item = K>,
    K: AsRef<OsStr>,
{
    unconsumed_environment_fields_from_paths(&environment_field_paths_from_keys(keys))
}

fn unconsumed_environment_fields_from_paths(
    env_field_paths: &[(String, String)],
) -> Vec<EnvironmentConfigWarning> {
    let mut warnings = env_field_paths
        .iter()
        .filter_map(|(variable, field_path)| environment_warning_for(variable, field_path))
        .collect::<Vec<_>>();
    warnings.sort_by(|left, right| left.variable.cmp(&right.variable));
    warnings
}

fn environment_field_paths_from_keys<I, K>(keys: I) -> Vec<(String, String)>
where
    I: IntoIterator<Item = K>,
    K: AsRef<OsStr>,
{
    keys.into_iter()
        .filter_map(|key| {
            let variable = key.as_ref().to_str()?.to_string();
            let field_path = env_key_to_field_path(&variable)?;
            Some((variable, field_path))
        })
        .collect()
}

fn source_overrides(
    base_value: &Option<(PathBuf, Value)>,
    profile_value: &Option<(PathBuf, Value)>,
    env_field_paths: &[(String, String)],
) -> Vec<ConfigSourceOverride> {
    let base_fields = source_field_paths(base_value);
    let profile_fields = source_field_paths(profile_value);
    let mut overrides = Vec::new();

    if let (Some((base_path, _)), Some((profile_path, _))) = (base_value, profile_value) {
        let source = file_source_label("profile file", profile_path);
        let overridden_source = file_source_label("base file", base_path);
        for field_path in profile_fields.intersection(&base_fields) {
            overrides.push(source_override(field_path, &source, &overridden_source));
        }
    }

    for (variable, field_path) in env_field_paths {
        if environment_field_is_ignored(field_path) || !is_known_field_path(field_path) {
            continue;
        }

        let overridden_source = if profile_fields.contains(field_path) {
            profile_value
                .as_ref()
                .map(|(path, _)| file_source_label("profile file", path))
        } else if base_fields.contains(field_path) {
            base_value
                .as_ref()
                .map(|(path, _)| file_source_label("base file", path))
        } else {
            None
        };

        if let Some(overridden_source) = overridden_source {
            let source = format!("environment variable {variable}");
            overrides.push(source_override(field_path, &source, &overridden_source));
        }
    }

    overrides.sort_by(|left, right| {
        left.field_path
            .cmp(&right.field_path)
            .then_with(|| left.source.cmp(&right.source))
            .then_with(|| left.overridden_source.cmp(&right.overridden_source))
    });
    overrides
}

fn source_fields(
    base_value: &Option<(PathBuf, Value)>,
    profile_value: &Option<(PathBuf, Value)>,
    env_field_paths: &[(String, String)],
) -> Vec<ConfigSourceField> {
    let mut fields = Vec::new();

    if let Some((base_path, base_toml)) = base_value {
        let source = file_source_label("base file", base_path);
        fields.extend(
            source_field_paths(base_value)
                .into_iter()
                .map(|field_path| source_field(&field_path, &source)),
        );
        fields.extend(github_sync_operator_token_source_fields(base_toml, &source));
    }

    if let Some((profile_path, profile_toml)) = profile_value {
        let source = file_source_label("profile file", profile_path);
        fields.extend(
            source_field_paths(profile_value)
                .into_iter()
                .map(|field_path| source_field(&field_path, &source)),
        );
        fields.extend(github_sync_operator_token_source_fields(
            profile_toml,
            &source,
        ));
    }

    fields.extend(env_field_paths.iter().filter_map(|(variable, field_path)| {
        if environment_field_is_ignored(field_path) || !is_known_field_path(field_path) {
            return None;
        }

        Some(source_field(
            field_path,
            &format!("environment variable {variable}"),
        ))
    }));

    fields.sort_by(|left, right| {
        left.field_path
            .cmp(&right.field_path)
            .then_with(|| left.source.cmp(&right.source))
    });
    fields
        .dedup_by(|left, right| left.field_path == right.field_path && left.source == right.source);
    fields
}

fn github_sync_operator_token_source_fields(root: &Value, source: &str) -> Vec<ConfigSourceField> {
    let mut entries = Vec::new();
    let Some(tokens) = root
        .get("github_sync")
        .and_then(|gs| gs.get("operator_tokens"))
        .and_then(Value::as_array)
    else {
        return entries;
    };
    for (index, item) in tokens.iter().enumerate() {
        let name = item
            .get("name")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("<unnamed>");
        let field_path = format!("github_sync.operator_tokens[{index}]");
        entries.push(ConfigSourceField {
            field_path: field_path.clone(),
            source: source.to_string(),
            message: format!("{field_path} (name={name}) came from {source} (token redacted)"),
        });
    }
    entries
}

fn source_field_paths(source: &Option<(PathBuf, Value)>) -> BTreeSet<String> {
    let mut fields = BTreeSet::new();
    if let Some((_, value)) = source {
        collect_value_field_paths("", value, &mut fields);
    }
    fields
}

fn collect_value_field_paths(prefix: &str, value: &Value, fields: &mut BTreeSet<String>) {
    match value {
        Value::Table(table) => {
            for (field, child) in table {
                collect_value_field_paths(&join_field_path(prefix, field), child, fields);
            }
        }
        Value::Array(items) => {
            if is_effective_source_field_path(prefix) {
                fields.insert(prefix.to_string());
            }
            // `github_sync.operator_tokens` entries are emitted with explicit
            // redacted `name` + source attribution by
            // `github_sync_operator_token_source_fields` (`OX-75` AC-1).
            if prefix == "github_sync.operator_tokens" {
                return;
            }
            for (index, item) in items.iter().enumerate() {
                if let Value::Table(item_table) = item {
                    for (field, child) in item_table {
                        collect_value_field_paths(
                            &format!("{prefix}[{index}].{field}"),
                            child,
                            fields,
                        );
                    }
                }
            }
        }
        _ => {
            if is_effective_source_field_path(prefix) {
                fields.insert(prefix.to_string());
            }
        }
    }
}

fn is_effective_source_field_path(field_path: &str) -> bool {
    !field_path.is_empty() && is_known_field_path(field_path)
}

fn file_source_label(kind: &str, path: &Path) -> String {
    format!("{kind} {}", path.display())
}

fn source_override(
    field_path: &str,
    source: &str,
    overridden_source: &str,
) -> ConfigSourceOverride {
    ConfigSourceOverride {
        field_path: field_path.to_string(),
        source: source.to_string(),
        overridden_source: overridden_source.to_string(),
        message: format!(
            "{source} overrides {overridden_source} for {field_path}; {}; suggested fix: if this override is unintended, {}; otherwise remove the duplicate lower-precedence setting from {overridden_source}",
            source_override_note(field_path),
            remove_source_field_action(source, field_path)
        ),
    }
}

fn source_field(field_path: &str, source: &str) -> ConfigSourceField {
    ConfigSourceField {
        field_path: field_path.to_string(),
        source: source.to_string(),
        message: format!(
            "{field_path} is set by {source}; {}. To change it, {}",
            source_value_omission_note(field_path),
            change_source_field_action(source, field_path)
        ),
    }
}

fn source_value_omission_note(field_path: &str) -> &'static str {
    if is_sensitive_source_field_path(field_path) {
        return "sensitive values are omitted; keep real credentials in deployment/environment secrets or approved SecretRef fields";
    }

    "values are omitted"
}

fn source_override_note(field_path: &str) -> String {
    let mut note = source_value_omission_note(field_path).to_string();
    if is_array_source_field_path(field_path) {
        note.push_str("; arrays replace lower-precedence values rather than append");
    }

    note
}

fn is_array_source_field_path(field_path: &str) -> bool {
    matches!(
        field_path,
        "monorepo.admin" | "monorepo.root_dirs" | "oauth.allowed_cors_origins" | "git.push_tokens"
    ) || field_path.starts_with("monorepo.admin[")
        || field_path.starts_with("monorepo.root_dirs[")
        || field_path.starts_with("oauth.allowed_cors_origins[")
        || field_path.starts_with("git.push_tokens[")
}

fn is_sensitive_source_field_path(field_path: &str) -> bool {
    matches!(
        field_path,
        "database.db_url"
            | "redis.url"
            | "object_storage.s3.access_key_id"
            | "object_storage.s3.secret_access_key"
            | "object_storage.s3.endpoint_url"
            | "object_storage.s3.public_endpoint_url"
            | "notification.webhook.token_ref"
            | "ci_checks.hmac_secret"
            | "bot_auth.hmac_secret"
            | "bot_auth.previous_hmac_secret"
    )
}

fn remove_source_field_action(source: &str, field_path: &str) -> String {
    if let Some(variable) = source.strip_prefix("environment variable ") {
        return format!("unset {variable}");
    }

    format!("remove {field_path} from {source}")
}

fn change_source_field_action(source: &str, field_path: &str) -> String {
    if let Some(variable) = source.strip_prefix("environment variable ") {
        return format!("update {variable} or unset it to fall back to lower-precedence sources");
    }

    format!("edit {field_path} in {source} or use a higher-precedence profile/env override")
}

fn env_key_to_field_path(variable: &str) -> Option<String> {
    if !variable.starts_with(MEGA_ENV_PREFIX) || is_reserved_mega_env_var(variable) {
        return None;
    }

    let suffix = variable.strip_prefix(MEGA_ENV_PREFIX)?;
    if suffix.is_empty() {
        return None;
    }

    Some(suffix.to_ascii_lowercase().replace("__", "."))
}

fn is_reserved_mega_env_var(variable: &str) -> bool {
    RESERVED_MEGA_ENV_VARS.contains(&variable)
}

fn environment_warning_for(variable: &str, field_path: &str) -> Option<EnvironmentConfigWarning> {
    let message = if !is_known_field_path(field_path) {
        format!(
            "{variable} maps to {field_path}, which is not recognized by Config and will be ignored; remove the variable or use a supported MEGA_* field path"
        )
    } else {
        return None;
    };

    Some(EnvironmentConfigWarning {
        variable: variable.to_string(),
        field_path: field_path.to_string(),
        message,
    })
}

fn environment_field_is_ignored(_field_path: &str) -> bool {
    false
}

fn is_known_field_path(field_path: &str) -> bool {
    let mut schema_path = String::new();
    let mut parts = field_path.split('.').peekable();

    while let Some(field) = parts.next() {
        // Strip array indices like `default_items[0]` down to `default_items`
        // so that per-element source diagnostics can be schema-checked.
        let field = field.split('[').next().unwrap_or(field);
        let Some(allowed_fields) = known_fields(&schema_path) else {
            return false;
        };
        if !allowed_fields.contains(&field) {
            return false;
        }

        if parts.peek().is_some() {
            schema_path = join_field_path(&schema_path, field);
        }
    }

    true
}

fn unknown_fields(value: &Value) -> Vec<ConfigWarning> {
    let mut warnings = Vec::new();

    if let Some(table) = value.as_table() {
        collect_unknown_fields("", "", table, &mut warnings);
    }

    warnings
}

fn collect_unknown_fields(
    schema_path: &str,
    display_path: &str,
    table: &toml::Table,
    warnings: &mut Vec<ConfigWarning>,
) {
    let Some(allowed_fields) = known_fields(schema_path) else {
        return;
    };

    for (field, value) in table {
        let schema_field_path = join_field_path(schema_path, field);
        let display_field_path = join_field_path(display_path, field);

        if !allowed_fields.contains(&field.as_str()) {
            warnings.push(ConfigWarning {
                field_path: display_field_path.clone(),
                message: format!(
                    "{display_field_path} is not recognized by Config and will be ignored; remove the field or add it to Config before relying on it"
                ),
            });
            continue;
        }

        if known_fields(&schema_field_path).is_some() {
            match value {
                Value::Table(child_table) => collect_unknown_fields(
                    &schema_field_path,
                    &display_field_path,
                    child_table,
                    warnings,
                ),
                Value::Array(items) => {
                    for (index, item) in items.iter().enumerate() {
                        if let Some(item_table) = item.as_table() {
                            collect_unknown_fields(
                                &schema_field_path,
                                &format!("{display_field_path}[{index}]"),
                                item_table,
                                warnings,
                            );
                        }
                    }
                }
                _ => {}
            }
        }
    }
}

fn join_field_path(prefix: &str, field: &str) -> String {
    if prefix.is_empty() {
        field.to_string()
    } else {
        format!("{prefix}.{field}")
    }
}

pub(crate) fn known_fields(path: &str) -> Option<&'static [&'static str]> {
    match path {
        "" => Some(&[
            "base_dir",
            "log",
            "database",
            "monorepo",
            "pack",
            "lfs",
            "object_storage",
            "oauth",
            "blame",
            "mst2",
            "redis",
            "buck",
            "artifacts",
            "artifacts_gc",
            "views",
            "notification",
            "vault",
            "oauth",
            "git",
            "oci",
            "agent_capture",
            "storage_events",
            "github_sync",
            "cedar",
            "traces",
            "ci_checks",
            "webhook_delivery",
            "bot_auth",
        ]),
        "log" => Some(&["level", "print_std", "with_ansi", "format"]),
        "database" => Some(&[
            "db_type",
            "db_url",
            "max_connection",
            "min_connection",
            "acquire_timeout",
            "connect_timeout",
            "sqlx_logging",
            "auto_migrate",
        ]),
        "monorepo" => Some(&[
            "import_dir",
            "admin",
            "root_dirs",
            "object_format",
            "rename",
            "push_policy",
            "max_push_commits",
        ]),
        "monorepo.rename" => Some(&["similarity_threshold", "rename_limit"]),
        "pack" => Some(&[
            "pack_decode_mem_size",
            "pack_decode_disk_size",
            "pack_decode_cache_path",
            "clean_cache_after_decode",
            "channel_message_size",
            "save_entry_concurrency",
        ]),
        "lfs" => Some(&["ssh", "local"]),
        "lfs.ssh" => Some(&["http_url"]),
        "lfs.local" => Some(&["lfs_file_path"]),
        "object_storage" => Some(&["storage_type", "s3", "gcs", "local"]),
        "object_storage.s3" => Some(&[
            "region",
            "bucket",
            "access_key_id",
            "secret_access_key",
            "endpoint_url",
            "public_endpoint_url",
        ]),
        "object_storage.gcs" => Some(&["bucket"]),
        "object_storage.local" => Some(&["root_dir"]),
        "blame" => Some(&[
            "max_lines_threshold",
            "max_size_threshold",
            "default_chunk_size",
            "max_commits_in_memory",
            "enable_caching",
        ]),
        "redis" => Some(&["url"]),
        "mst2" => Some(&[
            "fixed_build_views",
            "local_build_receipts",
            "scheduling_enabled",
            "region_hints_enabled",
            "prefetch_streams",
            "hydrate_reserved_streams",
            "authorization_epoch",
            "writer_epoch",
            "enabled",
            "instance_uuid",
            "publication_enabled",
            "frame_cache_bytes",
            "frame_cache_dir",
            "projection_observation_enabled",
            "auth_token",
            "reclamation_mode",
            "max_retention_bytes",
        ]),
        "buck" => Some(&[
            "session_timeout",
            "max_file_size",
            "max_files",
            "max_concurrent_uploads",
            "upload_concurrency_limit",
            "large_file_concurrency_limit",
            "large_file_threshold",
            "enable_session_cleanup",
            "cleanup_interval",
            "completed_retention_days",
        ]),
        "artifacts" => Some(&["enabled"]),
        "artifacts_gc" => Some(&["enable", "interval_secs", "grace_secs", "batch_limit"]),
        "views" => Some(&[
            "enabled",
            "worker_interval_secs",
            "batch_size",
            "max_append_walk",
            "sync_catch_up_commits",
            "max_filters",
            "max_concurrent_cold_starts",
            "register_rate_per_token",
            "allow_anonymous_register",
        ]),
        "notification" => Some(&["enabled", "webhook"]),
        "notification.webhook" => Some(&["enabled", "url", "token_ref"]),
        "vault" => Some(&["audit", "core_key_path"]),
        "vault.audit" => Some(&["enabled", "sink", "file_path", "fail_closed"]),
        // Strongly-typed OAuth / website session settings (OAuthConfig).
        "oauth" => Some(&[
            "allowed_cors_origins",
            "website_api_base_url",
            "session_cookie_names",
        ]),
        "git" => Some(&[
            "anonymous_access",
            "push_auth",
            "push_tokens",
            "ssh_receive_pack",
        ]),
        "git.push_tokens" => Some(&["name", "token", "paths"]),
        "oci" => Some(&["enabled", "accept_user_tokens", "max_upload_chunk_bytes"]),
        "agent_capture" => Some(&[
            "enabled",
            "tenant_id",
            "deployment_id",
            "max_blob_bytes",
            "max_file_blobs_per_session",
            "max_events_per_batch",
            "max_event_bytes",
            "lease_ttl_seconds",
            "ingest_tokens",
        ]),
        "agent_capture.ingest_tokens" => Some(&["name", "token", "paths", "tenant_id"]),
        "storage_events" => Some(&[
            "enabled",
            "installation_id",
            "max_in_flight",
            "connect_timeout_seconds",
            "request_timeout_seconds",
            "shutdown_grace_seconds",
            "targets",
        ]),
        "storage_events.targets" => Some(&[
            "id",
            "url",
            "secret_ref",
            "events",
            "git_paths",
            "oci_repositories",
            "lfs_paths",
            "include_unscoped_lfs",
        ]),
        "traces" => Some(&["enabled", "server_id", "scope", "public_read"]),
        "github_sync" => Some(&[
            "enabled",
            "ssh_host",
            "ssh_user",
            "ssh_host_key",
            "ssh_key_ref",
            "bindings",
            "operator_tokens",
            "advertise_timeout_seconds",
            "send_timeout_seconds",
            "report_timeout_seconds",
            "exit_timeout_seconds",
            "diagnostic_budget_bytes",
            "poll_interval_seconds",
        ]),
        "github_sync.bindings" => Some(&["id", "path", "remote"]),
        "github_sync.operator_tokens" => Some(&["name", "token", "bindings", "actions"]),
        "cedar" => Some(&["enforcement"]),
        "ci_checks" => Some(&[
            "enabled",
            "hmac_secret",
            "max_skew_secs",
            "nonce_retention_secs",
        ]),
        "webhook_delivery" => Some(&[
            "allow_http",
            "allow_loopback",
            "allowed_private_cidrs",
            "total_deadline_secs",
            "outbox_lease_secs",
            "max_in_flight",
            "max_redrive_age_secs",
        ]),
        "bot_auth" => Some(&[
            "enabled",
            "issuer",
            "audience",
            "kid",
            "hmac_secret",
            "previous_kid",
            "previous_hmac_secret",
            "max_skew_secs",
        ]),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn k8s_readiness_snowflake_env_vars_recognized() {
        for key in ["MEGA_SNOWFLAKE_DOMAIN", "MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER"] {
            assert!(unconsumed_environment_fields_from_keys([key]).is_empty());
            let typo = format!("{key}S");
            let warnings = unconsumed_environment_fields_from_keys([key, &typo]);
            assert_eq!(warnings.len(), 1);
            assert_eq!(warnings[0].variable, typo);
        }
    }

    #[test]
    fn k8s_readiness_worker_id_reserved() {
        assert!(
            unconsumed_environment_fields_from_keys(["MEGA_ID_GENERATOR_WORKER_ID"]).is_empty()
        );
        assert_eq!(
            unconsumed_environment_fields_from_keys(["MEGA_ID_GENERATOR_WORKER__ID"]).len(),
            1
        );
    }

    #[test]
    fn k8s_readiness_draining_env_recognized() {
        let recognized = "MEGA_SHUTDOWN_READINESS_DELAY_SECS";
        let typo = "MEGA_SHUTDOWN_READINESS_DELAY_SEC";
        assert!(unconsumed_environment_fields_from_keys([recognized]).is_empty());
        assert_eq!(
            unconsumed_environment_fields_from_keys([recognized, typo]).len(),
            1
        );
    }

    #[test]
    fn k8s_readiness_auto_migrate_known_field() {
        let fields = super::known_fields("database").unwrap();
        assert!(fields.contains(&"auto_migrate"));
        assert!(!fields.contains(&"auto_migrat"));
    }

    use std::sync::atomic::{AtomicUsize, Ordering};

    use async_trait::async_trait;

    use super::*;
    use crate::config::{
        GithubSyncBinding, MonoObjectFormat, PushAuth, PushPolicy, PushTokenConfig,
        StorageEventsTargetConfig, ViewsConfig,
        secret::{SecretRef, SecretResolver},
        template::config_init_template,
        testing::{EnvVarGuard, env_lock, isolated_config},
    };
    #[rustfmt::skip]
    use crate::orbit_api::factory::{GcsConfig, LocalConfig, ObjectStorageBackend, S3Config};

    fn valid_config() -> Config {
        isolated_config(std::env::temp_dir().join("mega2-config-validate-tests"))
    }

    fn legacy_env_test_child_phase(test_name: &str) -> Option<String> {
        match std::env::var("MEGA2_LEGACY_ENV_TEST_CHILD") {
            Err(std::env::VarError::NotPresent) => None,
            Ok(name) => {
                assert_eq!(name, test_name, "child test name");
                Some(std::env::var("MEGA2_LEGACY_ENV_TEST_PHASE").expect("child phase"))
            }
            Err(std::env::VarError::NotUnicode(_)) => panic!("invalid child test name"),
        }
    }

    fn run_legacy_env_test_child(test_name: &str, phase: &str, values: &[(&str, &str)]) {
        use std::{
            io::Read,
            process::{Child, Command, Stdio},
            sync::atomic::{AtomicBool, Ordering},
            thread,
            time::{Duration, Instant},
        };

        const OAUTH_KEYS: [&str; 3] = [
            "MEGA_OAUTH__CAMPSITE_API_DOMAIN",
            "MEGA_OAUTH__TINYSHIP_API_DOMAIN",
            "MEGA_OAUTH__API_STORE_BACKEND",
        ];
        let snapshot = || {
            std::env::vars_os()
                .filter(|(key, _)| {
                    OAUTH_KEYS
                        .iter()
                        .any(|name| key.as_os_str() == std::ffi::OsStr::new(name))
                        || key.to_string_lossy().starts_with("MEGA_MAIL__")
                })
                .collect::<std::collections::BTreeMap<_, _>>()
        };
        const OUTPUT_LIMIT: u64 = 1024 * 1024;
        struct ChildGuard(Child);
        impl Drop for ChildGuard {
            fn drop(&mut self) {
                let _ = self.0.kill();
                let _ = self.0.wait();
            }
        }

        let before = snapshot();
        let mut command = Command::new(std::env::current_exe().expect("test binary"));
        command
            .args([
                "--exact",
                test_name,
                "--nocapture",
                "--test-threads=1",
                "--color=never",
            ])
            .env("MEGA2_LEGACY_ENV_TEST_CHILD", test_name)
            .env("MEGA2_LEGACY_ENV_TEST_PHASE", phase)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        for key in OAUTH_KEYS {
            command.env_remove(key);
        }
        for key in before.keys() {
            command.env_remove(key);
        }
        for (key, value) in values {
            command.env(key, value);
        }
        let mut child = ChildGuard(
            command
                .spawn()
                .expect("spawn isolated legacy environment test"),
        );
        let stdout = child.0.stdout.take().expect("child stdout");
        let stderr = child.0.stderr.take().expect("child stderr");
        let too_large = AtomicBool::new(false);
        let deadline = Instant::now() + Duration::from_secs(20);
        let read = |stream: Box<dyn Read + Send>| {
            let mut bytes = Vec::new();
            stream
                .take(OUTPUT_LIMIT + 1)
                .read_to_end(&mut bytes)
                .expect("read child output");
            if bytes.len() as u64 > OUTPUT_LIMIT {
                too_large.store(true, Ordering::Release);
            }
            bytes
        };
        let (status, stdout, stderr) = thread::scope(|scope| {
            let stdout = scope.spawn(|| read(Box::new(stdout)));
            let stderr = scope.spawn(|| read(Box::new(stderr)));
            let result = loop {
                if too_large.load(Ordering::Acquire) {
                    break Err("isolated legacy environment test output limit exceeded");
                }
                if Instant::now() >= deadline {
                    break Err("isolated legacy environment test exceeded 20 seconds");
                }
                if snapshot() != before {
                    break Err(
                        "isolated legacy environment test changed parent legacy environment",
                    );
                }
                match child.0.try_wait() {
                    Ok(Some(status)) => break Ok(status),
                    Ok(None) => thread::sleep(Duration::from_millis(5)),
                    Err(_) => break Err("could not wait for isolated legacy environment test"),
                }
            };
            // Close pipes before joining readers, including every failure path.
            if result.is_err() {
                let _ = child.0.kill();
                let _ = child.0.wait();
            }
            (
                result,
                stdout.join().expect("stdout reader"),
                stderr.join().expect("stderr reader"),
            )
        });
        assert!(
            stdout.len() as u64 <= OUTPUT_LIMIT && stderr.len() as u64 <= OUTPUT_LIMIT,
            "child output limit"
        );
        let stdout = String::from_utf8_lossy(&stdout);
        let stderr = String::from_utf8_lossy(&stderr);
        assert!(
            status
                .expect("isolated legacy environment test completion")
                .success(),
            "{stdout}\n{stderr}"
        );
        assert_eq!(
            stdout
                .lines()
                .filter(|line| *line == format!("test {test_name} ... ok"))
                .count(),
            1,
            "{stdout}"
        );
        assert!(
            stdout
                .lines()
                .any(|line| line.starts_with("test result: ok. 1 passed; 0 failed; 0 ignored;")),
            "{stdout}"
        );
        assert!(snapshot() == before, "parent legacy environment changed");
    }

    fn assert_views_validation_error(config: Config, field: &str) {
        let err = config
            .validate()
            .expect_err("views config should be rejected");
        assert!(err.to_string().contains(field), "{err}");
    }

    #[test]
    fn mst2_frame_cache_has_an_independent_startup_budget() {
        let legacy: Mst2Config = toml::from_str("enabled = false").unwrap();
        assert_eq!(legacy.frame_cache_bytes, 0);
        assert!(legacy.frame_cache_dir.is_none());
        let mut config = valid_config();
        let handle = crate::config::reload::ConfigHandle::new(config.clone());
        config.mst2 =
            toml::from_str("frame_cache_bytes = 1048576\nframe_cache_dir = '/tmp'").unwrap();
        let report = handle.reload(config.clone()).unwrap();
        for field in ["mst2.frame_cache_bytes", "mst2.frame_cache_dir"] {
            assert!(is_known_field_path(field));
            assert!(report.restart_required_fields.contains(&field));
        }
        assert_eq!(handle.snapshot().unwrap().mst2.frame_cache_bytes, 0);
        config.mst2.frame_cache_dir = Some(Default::default());
        assert!(config.validate().is_err());
        assert!(toml::from_str::<Mst2Config>("frame_cache_bytes = -1").is_err());
    }

    #[test]
    fn mst2_scheduling_defaults_validation_and_live_kill_switches() {
        let legacy: Mst2Config = toml::from_str("enabled = false").unwrap();
        assert!(!legacy.scheduling_enabled && !legacy.region_hints_enabled);
        assert_eq!(
            (legacy.prefetch_streams, legacy.hydrate_reserved_streams),
            (0, 1)
        );
        for field in [
            "scheduling_enabled",
            "region_hints_enabled",
            "prefetch_streams",
            "hydrate_reserved_streams",
        ] {
            assert!(is_known_field_path(&format!("mst2.{field}")));
        }
        let mut candidate = valid_config();
        let handle = crate::config::reload::ConfigHandle::new(candidate.clone());
        for (reserved, prefetch) in [(0, 0), (8, 0), (1, 5)] {
            candidate.mst2.hydrate_reserved_streams = reserved;
            candidate.mst2.prefetch_streams = prefetch;
            assert!(candidate.validate().is_err());
        }
        candidate.mst2 = toml::from_str("scheduling_enabled=true\nregion_hints_enabled=true\nprefetch_streams=1\nhydrate_reserved_streams=2").unwrap();
        let report = handle.reload(candidate).unwrap();
        assert!(
            report
                .restart_required_fields
                .contains(&"mst2.prefetch_streams")
        );
        assert!(
            report
                .restart_required_fields
                .contains(&"mst2.hydrate_reserved_streams")
        );
        let live = handle.snapshot().unwrap();
        assert!(live.mst2.scheduling_enabled && live.mst2.region_hints_enabled);
        assert_eq!(
            (
                live.mst2.prefetch_streams,
                live.mst2.hydrate_reserved_streams
            ),
            (0, 1)
        );
        handle.reload(valid_config()).unwrap();
        let live = handle.snapshot().unwrap();
        assert!(!live.mst2.scheduling_enabled && !live.mst2.region_hints_enabled);
    }

    #[test]
    fn typed_projection_writer_is_default_off_and_requires_native_publication() {
        assert!(!Mst2Config::default().projection_observation_enabled);
        let loaded: Mst2Config = toml::from_str("enabled = false").unwrap();
        assert!(!loaded.projection_observation_enabled);
        let mut config = valid_config();
        config.mst2.projection_observation_enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".into());
        config.mst2.auth_token = Some(crate::config::secret::SecretString::new("test-mst2-token"));
        for (enabled, publication) in [(false, false), (false, true), (true, false)] {
            config.mst2.enabled = enabled;
            config.mst2.publication_enabled = publication;
            assert!(
                config
                    .validate()
                    .unwrap_err()
                    .to_string()
                    .contains("projection_observation_enabled")
            );
        }
        config.mst2.enabled = true;
        config.mst2.publication_enabled = true;
        config.validate().unwrap();
        assert!(is_known_field_path("mst2.projection_observation_enabled"));
    }

    #[test]
    fn fixed_build_views_require_a_private_provisional_service() {
        let mut config = valid_config();
        assert!(!config.mst2.local_build_receipts);
        assert!(is_known_field_path("mst2.local_build_receipts"));
        config.mst2.local_build_receipts = true;
        assert!(config.validate().is_err());
        config.mst2.local_build_receipts = false;
        assert!(!config.mst2.fixed_build_views);
        assert!(is_known_field_path("mst2.fixed_build_views"));
        config.mst2.fixed_build_views = true;
        assert!(config.validate().is_err());
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".into());
        config.mst2.auth_token = None;
        assert!(config.validate().is_err());
        config.mst2.auth_token = Some(crate::config::secret::SecretString::new("local-build-test"));
        config.validate().unwrap();
        for invalid in ["", "01", "+2", "-1", "a", "9223372036854775808"] {
            config.mst2.authorization_epoch = invalid.into();
            assert!(config.validate().is_err());
        }
        for valid in ["0", "73", "9223372036854775807"] {
            config.mst2.authorization_epoch = valid.into();
            config.validate().unwrap();
        }
        config.mst2.publication_enabled = true;
        assert!(config.validate().is_err());
    }

    #[test]
    fn config_validate_mst2_checks_enabled_identity_and_configured_token() {
        let mut config = valid_config();
        config.mst2.enabled = true;
        for instance_uuid in [
            None,
            Some(""),
            Some("invalid-uuid"),
            Some("00000000-0000-0000-0000-000000000000"),
        ] {
            config.mst2.instance_uuid = instance_uuid.map(str::to_owned);
            config.mst2.auth_token = Some(crate::config::secret::SecretString::new(
                "mst2-private-token-must-not-appear",
            ));
            let message = config
                .validate()
                .expect_err("enabled MST/2 requires a non-nil UUID")
                .to_string();
            assert!(message.contains("mst2.instance_uuid"), "{message}");
            assert!(
                !message.contains("mst2-private-token-must-not-appear"),
                "{message}"
            );
        }
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        for token in ["", " \t\n"] {
            config.mst2.auth_token = Some(crate::config::secret::SecretString::new(token));
            let message = config
                .validate()
                .expect_err("configured MST/2 token must not be blank")
                .to_string();
            assert!(message.contains("mst2.auth_token"), "{message}");
        }
        config.mst2.auth_token = None;
        let review_missing = config
            .validate()
            .expect_err("review mode with mst2.enabled=true must require mst2.auth_token")
            .to_string();
        assert!(
            review_missing.contains("mst2.auth_token"),
            "{review_missing}"
        );

        let mut trunk = storage_only_token();
        trunk.mst2.enabled = true;
        trunk.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        trunk.mst2.auth_token = None;
        trunk
            .validate()
            .expect("trunk + push_auth=token unauthenticated lab mode remains valid");

        config.mst2.auth_token = Some(crate::config::secret::SecretString::new("mst2-test-token"));
        config.mst2.publication_enabled = true;
        config
            .validate()
            .expect("authenticated publication config is valid");
        config.mst2.enabled = false;
        config.mst2.publication_enabled = false;
        config.mst2.instance_uuid = None;
        config.mst2.auth_token = None;
        config
            .validate()
            .expect("disabled MST/2 defaults remain valid");
    }

    #[test]
    fn review_mst2_requires_token() {
        let mut config = valid_config();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        config.mst2.auth_token = None;
        assert!(
            config.validate().is_err(),
            "review mode with enabled MST/2 and missing auth_token must fail validation"
        );
    }

    #[test]
    fn config_validate_mst2_publication_enabled_requires_instance_uuid() {
        let mut config = valid_config();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
        config.mst2.enabled = false;
        config.mst2.publication_enabled = true;
        config.mst2.auth_token = None;
        for instance_uuid in [
            None,
            Some(""),
            Some("not-a-uuid"),
            Some("00000000-0000-0000-0000-000000000000"),
        ] {
            config.mst2.instance_uuid = instance_uuid.map(str::to_owned);
            let message = config
                .validate()
                .expect_err("publication_enabled without enabled still requires valid non-nil UUID")
                .to_string();
            assert!(message.contains("mst2.instance_uuid"), "{message}");
        }
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        config
            .validate()
            .expect("publication_enabled with enabled=false does not require mst2.auth_token");
    }

    #[test]
    fn review_mst2_error_names_token() {
        let mut config = valid_config();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        config.mst2.auth_token = None;
        let err = config
            .validate()
            .expect_err("review mode enabled MST/2 without auth_token must fail")
            .to_string();
        assert!(err.contains("mst2.auth_token"), "unexpected error: {err}");
    }

    #[test]
    fn review_mst2_with_token_ok() {
        let mut config = valid_config();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        config.mst2.auth_token = Some(crate::config::secret::SecretString::new(
            "review-mst2-token",
        ));
        config
            .validate()
            .expect("review mode enabled MST/2 with auth_token must pass validation");
    }

    #[test]
    fn storage_only_mst2_lab_mode_ok() {
        let mut config = storage_only_token();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Trunk);
        assert_eq!(config.git.push_auth, Some(PushAuth::Token));
        config.mst2.enabled = true;
        config.mst2.instance_uuid = Some("12345678-1234-4234-9234-123456789abc".to_string());
        config.mst2.auth_token = None;
        config.validate().expect(
            "storage-only (trunk + push_auth=token) enabled MST/2 without auth_token remains valid",
        );
    }

    #[test]
    fn review_mst2_disabled_ok() {
        let mut config = valid_config();
        assert_eq!(config.monorepo.push_policy, PushPolicy::Review);
        config.mst2.enabled = false;
        config.mst2.instance_uuid = None;
        config.mst2.auth_token = None;
        config
            .validate()
            .expect("review mode with mst2.enabled=false and no auth_token must pass validation");
    }

    #[test]
    fn config_load_str_accepts_mst2_and_expands_file_token_without_reexpansion() {
        let lock = env_lock();
        let _enabled = EnvVarGuard::remove(&lock, "MEGA_MST2__ENABLED");
        let _identity = EnvVarGuard::remove(&lock, "MEGA_MST2__INSTANCE_UUID");
        let _publication = EnvVarGuard::remove(&lock, "MEGA_MST2__PUBLICATION_ENABLED");
        let _token = EnvVarGuard::remove(&lock, "MEGA_MST2__AUTH_TOKEN");
        let dir = tempfile::tempdir().expect("temp dir");
        let token_file = dir.path().join("mst2-token");
        let token = "literal-${must_not_be_reexpanded}";
        std::fs::write(&token_file, format!("{token}\n")).expect("write private test token");
        let file_placeholder = format!("${{file:{}}}", token_file.display());
        let content = format!(
            "{}\n[mst2]\nenabled = true\ninstance_uuid = \"12345678-1234-4234-9234-123456789abc\"\npublication_enabled = false\nauth_token = {}\n",
            config_init_template(dir.path()),
            toml::Value::String(file_placeholder),
        );
        let loaded =
            Config::load_str(&content).expect("ordinary config loader must recognize MST/2");
        assert!(loaded.mst2.enabled);
        assert!(!loaded.mst2.publication_enabled);
        assert_eq!(
            loaded
                .mst2
                .auth_token
                .as_ref()
                .map(|token| token.expose_secret()),
            Some(token)
        );
        loaded
            .validate()
            .expect("expanded MST/2 config must validate");
        assert!(
            known_unconsumed_fields(&toml::from_str(&content).expect("parse source")).is_empty()
        );
        for field in [
            "enabled",
            "instance_uuid",
            "publication_enabled",
            "auth_token",
        ] {
            assert!(is_known_field_path(&format!("mst2.{field}")));
        }
        assert!(!is_known_field_path("mst2.auth_token.extra"));
        assert!(!is_known_field_path("mst2.typo"));
        std::fs::write(&token_file, "\n").expect("write empty private test token");
        let empty_token =
            Config::load_str(&content).expect("file token still uses ordinary expansion");
        let message = empty_token
            .validate()
            .expect_err("expanded empty token must fail semantic validation")
            .to_string();
        assert!(message.contains("mst2.auth_token"), "{message}");
    }

    #[test]
    fn config_load_str_rejects_mst2_typo_and_unknown_nested_table() {
        let content = r#"
            [mst2]
            enabled = false
            publication_enabeld = true
            [mst2.credentials]
            auth_token = "private-value-must-not-appear"
        "#;
        let message = Config::load_str(content)
            .expect_err("MST/2 unknown fields must fail closed")
            .to_string();
        assert!(message.contains("mst2.publication_enabeld"), "{message}");
        assert!(message.contains("mst2.credentials"), "{message}");
        assert!(
            !message.contains("private-value-must-not-appear"),
            "{message}"
        );
    }

    #[test]
    fn config_validate_accepts_default_isolated_test_config() {
        valid_config()
            .validate()
            .expect("isolated test config should validate");
    }

    #[test]
    fn views_defaults_match_design() {
        let _lock = env_lock();
        let defaults = ViewsConfig::default();
        assert_eq!(
            defaults,
            ViewsConfig {
                enabled: false,
                worker_interval_secs: 10,
                batch_size: 1_000,
                max_append_walk: 1_000,
                sync_catch_up_commits: 64,
                max_filters: 100,
                max_concurrent_cold_starts: 2,
                register_rate_per_token: 10,
                allow_anonymous_register: false,
            }
        );

        let source = include_str!("../../config/config-review.toml");
        assert_eq!(
            Config::load_str(source)
                .expect("review config without views")
                .views,
            defaults
        );

        for (field, value) in [
            ("enabled", "true"),
            ("worker_interval_secs", "11"),
            ("batch_size", "1001"),
            ("max_append_walk", "1001"),
            ("sync_catch_up_commits", "65"),
            ("max_filters", "101"),
            ("max_concurrent_cold_starts", "3"),
            ("register_rate_per_token", "11"),
            ("allow_anonymous_register", "true"),
        ] {
            let config = Config::load_str(&format!("{source}\n[views]\n{field} = {value}\n"))
                .unwrap_or_else(|err| panic!("{field}: {err}"));
            let mut expected = defaults.clone();
            match field {
                "enabled" => expected.enabled = true,
                "worker_interval_secs" => expected.worker_interval_secs = 11,
                "batch_size" => expected.batch_size = 1_001,
                "max_append_walk" => expected.max_append_walk = 1_001,
                "sync_catch_up_commits" => expected.sync_catch_up_commits = 65,
                "max_filters" => expected.max_filters = 101,
                "max_concurrent_cold_starts" => expected.max_concurrent_cold_starts = 3,
                "register_rate_per_token" => expected.register_rate_per_token = 11,
                "allow_anonymous_register" => expected.allow_anonymous_register = true,
                _ => unreachable!("declared views field"),
            }
            assert_eq!(config.views, expected, "{field}");
        }
    }

    #[test]
    fn views_rejects_input_outside_design_table() {
        let _lock = env_lock();
        let source = include_str!("../../config/config-review.toml");
        for (field, value) in [
            ("foo", "1"),
            ("gc_grace_secs", "86400"),
            ("gc_batch_limit", "1000"),
            ("idle_recycle_secs", "7200"),
            ("max_in_lock_catch_up", "256"),
            ("allow_anonymous_push", "true"),
        ] {
            let err = Config::load_str(&format!("{source}\n[views]\n{field} = {value}\n"))
                .expect_err("field outside the P0 table must fail");
            assert!(err.to_string().contains(&format!("views.{field}")), "{err}");
        }

        let mut config = valid_config();
        config.views.worker_interval_secs = 0;
        assert_views_validation_error(config, "views.worker_interval_secs");

        let mut config = valid_config();
        config.views.batch_size = 0;
        config.views.sync_catch_up_commits = 0;
        assert_views_validation_error(config, "views.batch_size");

        let mut config = valid_config();
        config.views.batch_size = 10_001;
        assert_views_validation_error(config, "views.batch_size");

        for max_append_walk in [0, 100_001] {
            let mut config = valid_config();
            config.views.max_append_walk = max_append_walk;
            assert_views_validation_error(config, "views.max_append_walk");
        }
        for batch_size in [1_000, 10] {
            let mut config = valid_config();
            config.views.batch_size = batch_size;
            config.views.sync_catch_up_commits = batch_size + 1;
            assert_views_validation_error(config, "views.sync_catch_up_commits");
        }
        for field in [
            "max_filters",
            "max_concurrent_cold_starts",
            "register_rate_per_token",
        ] {
            let mut config = valid_config();
            match field {
                "max_filters" => config.views.max_filters = 0,
                "max_concurrent_cold_starts" => config.views.max_concurrent_cold_starts = 0,
                "register_rate_per_token" => config.views.register_rate_per_token = 0,
                _ => unreachable!("declared views field"),
            }
            assert_views_validation_error(config, &format!("views.{field}"));
        }

        let mut configs = Vec::new();
        let mut config = valid_config();
        config.views.worker_interval_secs = 1;
        configs.push(config);
        let mut config = valid_config();
        config.views.batch_size = 1;
        config.views.sync_catch_up_commits = 1;
        configs.push(config);
        let mut config = valid_config();
        config.views.batch_size = 10_000;
        configs.push(config);
        for max_append_walk in [1, 100_000] {
            let mut config = valid_config();
            config.views.max_append_walk = max_append_walk;
            configs.push(config);
        }
        for sync_catch_up_commits in [0, 1_000] {
            let mut config = valid_config();
            config.views.sync_catch_up_commits = sync_catch_up_commits;
            configs.push(config);
        }
        for field in [
            "max_filters",
            "max_concurrent_cold_starts",
            "register_rate_per_token",
        ] {
            let mut config = valid_config();
            match field {
                "max_filters" => config.views.max_filters = 1,
                "max_concurrent_cold_starts" => config.views.max_concurrent_cold_starts = 1,
                "register_rate_per_token" => config.views.register_rate_per_token = 1,
                _ => unreachable!("declared views field"),
            }
            configs.push(config);
        }
        for config in configs {
            config
                .validate()
                .expect("views range boundary should validate");
        }
    }

    #[test]
    fn views_enabled_requires_trunk_sha1() {
        let mut config = valid_config();
        config.views.enabled = true;
        assert_views_validation_error(config, "[views] enabled=true requires");

        for object_format in [MonoObjectFormat::Sha256, MonoObjectFormat::Blake3] {
            let mut config = storage_only_none();
            config.views.enabled = true;
            config.monorepo.object_format = object_format;
            assert_views_validation_error(config, "[views] enabled=true requires");
        }

        let mut config = storage_only_none();
        config.views.enabled = true;
        config
            .validate()
            .expect("enabled views must allow trunk sha1");

        let mut config = valid_config();
        config.views.enabled = false;
        config.validate().expect("disabled views must allow review");

        for object_format in [MonoObjectFormat::Sha256, MonoObjectFormat::Blake3] {
            let mut config = storage_only_none();
            config.views.enabled = false;
            config.monorepo.object_format = object_format;
            config
                .validate()
                .expect("disabled views must allow non-sha1 formats");
        }
    }

    #[test]
    fn config_validate_rejects_non_postgres_database_type() {
        let mut config = valid_config();
        config.database.db_type = "mysql".to_string();

        let err = config.validate().expect_err("database type should fail");

        assert!(err.to_string().contains("database.db_type"));
    }

    #[test]
    fn config_validate_accepts_default_notification_config() {
        let mut config = valid_config();
        config.notification = Some(crate::config::NotificationConfig::default());

        config
            .validate()
            .expect("default notification config should validate");
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_product_email_keys() {
        let removed = ["website_mail", "_base_url"].concat();
        let value = toml::from_str::<Value>(&format!(
            r#"
            [notification]
            enabled = true
            {removed} = "https://website.internal"
            "#
        ))
        .unwrap();

        let err =
            reject_unknown_fields(&value).expect_err("removed product-email keys must fail closed");
        let message = err.to_string();
        assert!(
            message.contains(&format!("notification.{removed}")),
            "{message}"
        );
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_notification_delivery_defaults() {
        let removed_mode = ["default_", "delivery_mode"].concat();
        let removed_locale = ["default_", "locale"].concat();
        let value = toml::from_str::<Value>(&format!(
            r#"
            [notification]
            enabled = true
            {removed_mode} = "in_app"
            {removed_locale} = "en-US"
            "#
        ))
        .unwrap();

        let err = reject_unknown_fields(&value)
            .expect_err("removed notification delivery defaults must fail closed");
        let message = err.to_string();
        assert!(
            message.contains(&format!("notification.{removed_mode}")),
            "{message}"
        );
        assert!(
            message.contains(&format!("notification.{removed_locale}")),
            "{message}"
        );
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_incoming_webhook_section() {
        let removed = ["sl", "ack"].concat();
        let value = toml::from_str::<Value>(&format!(
            r#"
            [notification.{removed}]
            enabled = true
            "#
        ))
        .unwrap();

        let err = reject_unknown_fields(&value)
            .expect_err("removed incoming-webhook section must fail closed");
        let message = err.to_string();
        assert!(
            message.contains(&format!("notification.{removed}")),
            "{message}"
        );
    }

    #[test]
    fn config_validate_rejects_enabled_webhook_without_url() {
        let mut config = valid_config();
        config.notification = Some(crate::config::NotificationConfig {
            webhook: Some(crate::config::WebhookConfig {
                enabled: true,
                url: "   ".to_string(),
                token_ref: None,
            }),
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("enabled webhook without url should fail");
        assert!(err.to_string().contains("notification.webhook.url"));
    }

    #[test]
    fn config_validate_accepts_webhook_with_token_ref_in_namespace() {
        let mut config = valid_config();
        config.notification = Some(crate::config::NotificationConfig {
            webhook: Some(crate::config::WebhookConfig {
                enabled: true,
                url: "https://hooks.example.com/notify".to_string(),
                token_ref: Some(
                    crate::config::secret::SecretRef::parse(
                        "vault://secret/config/prod/notification/webhook/token#value",
                    )
                    .unwrap(),
                ),
            }),
            ..Default::default()
        });

        config
            .validate()
            .expect("webhook with correct namespace should validate");
    }

    #[test]
    fn k8s_readiness_core_key_path_rejects_blank() {
        assert!(known_fields("vault").unwrap().contains(&"core_key_path"));
        for value in ["", " ", "\t\n", "\u{3000}"] {
            let mut config = valid_config();
            config.vault = Some(VaultConfig {
                core_key_path: Some(value.into()),
                ..Default::default()
            });
            let error = config.validate().unwrap_err();
            assert!(error.to_string().contains("vault.core_key_path"));
        }
        let valid = VaultConfig {
            core_key_path: Some("dir with spaces/key".into()),
            ..Default::default()
        };
        validate_vault_config(&valid).unwrap();
    }

    #[test]
    fn config_validate_rejects_unsupported_vault_audit_sink() {
        let mut config = valid_config();
        config.vault = Some(crate::config::VaultConfig {
            core_key_path: None,
            audit: crate::config::VaultAuditConfig {
                sink: "syslog".to_string(),
                ..Default::default()
            },
        });

        let err = config
            .validate()
            .expect_err("unsupported vault audit sink should fail");
        assert!(err.to_string().contains("vault.audit.sink"));
    }

    #[test]
    fn config_validate_rejects_file_audit_sink_without_path() {
        let mut config = valid_config();
        config.vault = Some(crate::config::VaultConfig {
            core_key_path: None,
            audit: crate::config::VaultAuditConfig {
                sink: "file".to_string(),
                file_path: None,
                ..Default::default()
            },
        });

        let err = config
            .validate()
            .expect_err("file audit sink without path should fail");
        assert!(err.to_string().contains("vault.audit.file_path"));
    }

    #[test]
    fn config_validate_accepts_file_audit_sink_with_path() {
        let mut config = valid_config();
        config.vault = Some(crate::config::VaultConfig {
            core_key_path: None,
            audit: crate::config::VaultAuditConfig {
                sink: "file".to_string(),
                file_path: Some(std::path::PathBuf::from("/var/log/mega2/vault-audit.jsonl")),
                fail_closed: true,
                ..Default::default()
            },
        });

        config
            .validate()
            .expect("file audit sink with a path should validate");
    }

    #[test]
    fn config_validate_accepts_oauth_cors_origins() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec![
                "http://localhost:3000".to_string(),
                "https://app.example.com".to_string(),
            ],
            ..Default::default()
        });

        config
            .validate()
            .expect("valid oauth cors origins should validate");
    }

    #[test]
    fn config_validate_rejects_empty_oauth_website_api_base_url() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: String::new(),
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("empty oauth website_api_base_url should fail");
        assert!(err.to_string().contains("oauth.website_api_base_url"));
    }

    #[test]
    fn config_validate_rejects_invalid_oauth_website_api_base_url() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "not-a-url".to_string(),
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("invalid oauth website_api_base_url should fail");
        assert!(err.to_string().contains("oauth.website_api_base_url"));
    }

    #[test]
    fn config_validate_rejects_oauth_website_api_base_url_with_path() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "https://example.com/foo".to_string(),
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth website_api_base_url with path should fail");
        assert!(
            err.to_string().contains("path, query, or fragment"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn config_validate_rejects_oauth_website_api_base_url_with_userinfo() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "https://user@example.com".to_string(),
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth website_api_base_url with userinfo should fail");
        assert!(
            err.to_string().contains("userinfo"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn config_validate_rejects_legacy_oauth_environment_variables() {
        const TEST_NAME: &str =
            "config::validate::tests::config_validate_rejects_legacy_oauth_environment_variables";
        match legacy_env_test_child_phase(TEST_NAME) {
            None => {
                run_legacy_env_test_child(
                    TEST_NAME,
                    "oauth",
                    &[("MEGA_OAUTH__CAMPSITE_API_DOMAIN", "http://legacy.example")],
                );
                return;
            }
            Some(phase) => assert_eq!(phase, "oauth", "child phase"),
        }
        let config = valid_config();
        let err = config
            .validate()
            .expect_err("legacy MEGA_OAUTH__CAMPSITE_API_DOMAIN should fail validate");
        assert!(
            err.to_string().contains("MEGA_OAUTH__CAMPSITE_API_DOMAIN"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn config_validate_rejects_legacy_mail_environment_variables() {
        const TEST_NAME: &str =
            "config::validate::tests::config_validate_rejects_legacy_mail_environment_variables";
        match legacy_env_test_child_phase(TEST_NAME) {
            None => {
                run_legacy_env_test_child(TEST_NAME, "mail", &[("MEGA_MAIL__ENABLED", "true")]);
                return;
            }
            Some(phase) => assert_eq!(phase, "mail", "child phase"),
        }
        let config = valid_config();
        let err = config
            .validate()
            .expect_err("legacy MEGA_MAIL__ENABLED should fail validate");
        assert!(
            err.to_string().contains("MEGA_MAIL__ENABLED"),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn config_validate_accepts_default_session_cookie_names() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            ..Default::default()
        });

        config
            .validate()
            .expect("default session cookie names should validate");
        assert_eq!(
            config.oauth.as_ref().unwrap().session_cookie_names,
            vec![
                "better-auth.session_token".to_string(),
                "__Secure-better-auth.session_token".to_string(),
            ]
        );
    }

    #[test]
    fn require_oauth_for_http_service_rejects_missing_oauth_section() {
        let config = valid_config();
        let err = require_oauth_for_http_service(&config)
            .expect_err("service http should require oauth section");
        assert!(err.to_string().contains("service http requires [oauth]"));
    }

    #[test]
    fn require_oauth_for_http_service_skips_when_push_auth_is_set() {
        let mut config = valid_config();
        config.oauth = None;
        config.git.push_auth = Some(crate::config::PushAuth::None);
        require_oauth_for_http_service(&config)
            .expect("storage-only HTTP must not require [oauth]");
    }

    #[test]
    fn require_oauth_for_http_service_rejects_empty_website_api_base_url() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig::default());

        let err = require_oauth_for_http_service(&config)
            .expect_err("service http should reject empty website_api_base_url");
        assert!(err.to_string().contains("oauth.website_api_base_url"));
    }

    #[test]
    fn config_validate_rejects_oauth_origin_with_whitespace() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec!["http://has space.example.com".to_string()],
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth origin with whitespace should fail");
        assert!(err.to_string().contains("oauth.allowed_cors_origins"));
    }

    #[test]
    fn config_validate_rejects_empty_oauth_origin() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec!["  ".to_string()],
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("empty oauth origin should fail");
        assert!(err.to_string().contains("oauth.allowed_cors_origins"));
    }

    #[test]
    fn config_validate_rejects_oauth_origin_with_path() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec!["https://app.example.com/callback".to_string()],
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth origin with a path should fail");
        assert!(err.to_string().contains("path"));
    }

    #[test]
    fn config_validate_rejects_oauth_origin_with_non_http_scheme() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec!["ftp://app.example.com".to_string()],
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth origin with non-http scheme should fail");
        assert!(err.to_string().contains("scheme"));
    }

    #[test]
    fn config_validate_rejects_oauth_origin_with_query_or_fragment() {
        for bad in [
            "https://app.example.com?x=1",
            "https://app.example.com#frag",
        ] {
            let mut config = valid_config();
            config.oauth = Some(crate::config::OAuthConfig {
                website_api_base_url: "http://127.0.0.1:17001".to_string(),
                allowed_cors_origins: vec![bad.to_string()],
                ..Default::default()
            });
            let err = config
                .validate()
                .expect_err("oauth origin with query/fragment should fail")
                .to_string();
            assert!(
                err.contains("path, query, or fragment"),
                "unexpected error for {bad}: {err}"
            );
        }
    }

    #[test]
    fn config_validate_rejects_oauth_origin_without_scheme() {
        let mut config = valid_config();
        config.oauth = Some(crate::config::OAuthConfig {
            website_api_base_url: "http://127.0.0.1:17001".to_string(),
            allowed_cors_origins: vec!["app.example.com".to_string()],
            ..Default::default()
        });

        let err = config
            .validate()
            .expect_err("oauth origin without scheme should fail");
        assert!(err.to_string().contains("scheme://host"));
    }

    #[test]
    fn config_validate_rejects_non_postgres_database_url_scheme() {
        let mut config = valid_config();
        config.database.db_url = "mysql://mono:mono@localhost:3306/mono".to_string();

        let err = config
            .validate()
            .expect_err("database URL scheme should fail");

        assert!(err.to_string().contains("database.db_url scheme"));
    }

    #[test]
    fn config_validate_rejects_invalid_database_pool_settings() {
        let mut config = valid_config();
        config.database.max_connection = 0;
        let err = config
            .validate()
            .expect_err("zero max connections should fail");
        assert!(err.to_string().contains("database.max_connection"));

        let mut config = valid_config();
        config.database.min_connection = config.database.max_connection + 1;
        let err = config
            .validate()
            .expect_err("min connections above max should fail");
        assert!(err.to_string().contains("database.min_connection"));

        let mut config = valid_config();
        config.database.acquire_timeout = 0;
        let err = config
            .validate()
            .expect_err("zero acquire timeout should fail");
        assert!(err.to_string().contains("database.acquire_timeout"));

        let mut config = valid_config();
        config.database.connect_timeout = 0;
        let err = config
            .validate()
            .expect_err("zero connect timeout should fail");
        assert!(err.to_string().contains("database.connect_timeout"));
    }

    #[test]
    fn config_validate_rejects_invalid_monorepo_settings() {
        let mut config = valid_config();
        config.monorepo.import_dir = PathBuf::new();
        let err = config
            .validate()
            .expect_err("empty monorepo import dir should fail");
        assert!(err.to_string().contains("monorepo.import_dir"));

        let mut config = valid_config();
        config.monorepo.root_dirs.clear();
        let err = config
            .validate()
            .expect_err("empty monorepo root dirs should fail");
        assert!(err.to_string().contains("monorepo.root_dirs"));

        let mut config = valid_config();
        config.monorepo.root_dirs = vec!["".to_string()];
        let err = config
            .validate()
            .expect_err("blank monorepo root dir should fail");
        assert!(err.to_string().contains("monorepo.root_dirs[0]"));

        let mut config = valid_config();
        config.monorepo.admin = vec!["".to_string()];
        let err = config
            .validate()
            .expect_err("blank monorepo admin should fail");
        assert!(err.to_string().contains("monorepo.admin[0]"));

        let mut config = valid_config();
        config.monorepo.rename.similarity_threshold = 101;
        let err = config
            .validate()
            .expect_err("rename similarity threshold above 100 should fail");
        assert!(
            err.to_string()
                .contains("monorepo.rename.similarity_threshold")
        );
    }

    const SHIPPED_CONFIGS: [(&str, &str); 4] = [
        (
            "config/config.toml",
            include_str!("../../config/config.toml"),
        ),
        (
            "config/config-review.toml",
            include_str!("../../config/config-review.toml"),
        ),
        (
            "config/config-storage-only.toml",
            include_str!("../../config/config-storage-only.toml"),
        ),
        (
            "config/config-storage-only.none.toml",
            include_str!("../../config/config-storage-only.none.toml"),
        ),
    ];

    fn monorepo_shape_error(root_dirs: &[&str], import_dir: &str) -> String {
        let mut config = valid_config();
        config.monorepo.root_dirs = root_dirs.iter().map(|name| name.to_string()).collect();
        config.monorepo.import_dir = PathBuf::from(import_dir);
        config
            .validate()
            .map(|()| format!("accepted {root_dirs:?} / {import_dir:?}"))
            .unwrap_or_else(|err| err.to_string())
    }

    #[test]
    fn monorepo_root_dirs_rejects_invalid_entries() {
        for (root_dirs, field) in [
            (
                vec!["third-party", "project", "project"],
                "monorepo.root_dirs[2]",
            ),
            (vec!["third-party", "a/b"], "monorepo.root_dirs[1]"),
            (vec!["third-party", "/project"], "monorepo.root_dirs[1]"),
            (vec!["third-party", "a\\b"], "monorepo.root_dirs[1]"),
            (vec!["third-party", "."], "monorepo.root_dirs[1]"),
            (vec!["third-party", ".."], "monorepo.root_dirs[1]"),
            (vec!["third-party", ""], "monorepo.root_dirs[1]"),
            (vec!["third-party", "a\0b"], "monorepo.root_dirs[1]"),
            (vec!["third-party", " project"], "monorepo.root_dirs[1]"),
            (vec!["third-party", "project "], "monorepo.root_dirs[1]"),
            (vec!["third-party", ".GIT"], "monorepo.root_dirs[1]"),
            (vec!["third-party", ".cedar"], "monorepo.root_dirs[1]"),
            (
                vec!["third-party", ".mega_cedar.json"],
                "monorepo.root_dirs[1]",
            ),
            (vec!["third-party", ".buckroot"], "monorepo.root_dirs[1]"),
            (vec!["third-party", ".buckconfig"], "monorepo.root_dirs[1]"),
        ] {
            let err = monorepo_shape_error(&root_dirs, "/third-party");
            assert!(err.contains(field), "{root_dirs:?}: {err}");
        }

        let mut config = valid_config();
        config.monorepo.root_dirs = ["third-party", ".config", "v1.2", "my project"]
            .map(str::to_string)
            .to_vec();
        validate_monorepo_config(&config.monorepo)
            .expect("single-component names with dots or inner spaces are valid");

        // The historical .cedar name stays reserved even though it is no longer seeded.
        let (_, _, root) = crate::jupiter::utils::converter::init_trees(&config.monorepo);
        for item in &root.tree_items {
            assert!(
                config.monorepo.root_dirs.contains(&item.name)
                    || INIT_ROOT_RESERVED_NAMES.contains(&item.name.as_str()),
                "init_trees root entry {:?} is neither a root dir nor reserved",
                item.name
            );
        }
        for reserved in INIT_ROOT_RESERVED_NAMES {
            let seeded = root.tree_items.iter().any(|item| item.name == reserved);
            assert_eq!(
                seeded,
                reserved != ".cedar",
                "unexpected initialization for reserved name {reserved:?}"
            );
        }
    }

    #[test]
    fn monorepo_import_dir_shape() {
        for import_dir in [
            "/",
            "third-party",
            "/third-party/",
            "//third-party",
            "/third-party/./vendor",
            "/third-party/../project",
            " /third-party",
            "/third\\party",
            "/third-party\0",
        ] {
            let err = monorepo_shape_error(&["third-party", "project"], import_dir);
            assert!(err.contains("monorepo.import_dir"), "{import_dir:?}: {err}");
        }
        let err = monorepo_shape_error(&["third-party"], "/third-party/ven\0dor");
        assert!(
            err.contains("monorepo.import_dir") && err.contains("NUL"),
            "{err}"
        );

        let err = monorepo_shape_error(&["project"], "/vendor");
        assert!(
            err.contains("monorepo.import_dir") && err.contains("monorepo.root_dirs"),
            "{err}"
        );

        for import_dir in ["/third-party", "/third-party/vendor"] {
            let mut config = valid_config();
            config.monorepo.root_dirs = vec!["third-party".to_string(), "project".to_string()];
            config.monorepo.import_dir = PathBuf::from(import_dir);
            validate_monorepo_config(&config.monorepo)
                .unwrap_or_else(|err| panic!("{import_dir:?} must validate: {err}"));
        }
    }

    #[test]
    fn view_reserved_names_rejected() {
        for enabled in [false, true] {
            for reserved in crate::ceres::view::VIEW_URL_RESERVED_NAMES {
                let mut config = storage_only_none();
                config.views.enabled = enabled;
                config.monorepo.root_dirs = vec!["third-party".to_string(), reserved.to_string()];
                config.monorepo.import_dir = PathBuf::from("/third-party");
                let err = config
                    .validate()
                    .expect_err("reserved root directory must be rejected")
                    .to_string();
                assert!(err.contains("monorepo.root_dirs[1]"), "{reserved}: {err}");
                assert!(err.contains("reserved"), "{reserved}: {err}");

                let mut config = storage_only_none();
                config.views.enabled = enabled;
                config.monorepo.root_dirs = vec!["third-party".to_string()];
                config.monorepo.import_dir = PathBuf::from(format!("/{reserved}/vendor"));
                let err = config
                    .validate()
                    .expect_err("reserved import-directory first component must be rejected")
                    .to_string();
                assert!(err.contains("monorepo.import_dir"), "{reserved}: {err}");
                assert!(err.contains("reserved"), "{reserved}: {err}");
            }

            let mut config = storage_only_none();
            config.views.enabled = enabled;
            config.monorepo.root_dirs = ["third-party", ".viewer", ".filters", ".View"]
                .map(str::to_string)
                .to_vec();
            config.monorepo.import_dir = PathBuf::from("/third-party/.view");
            config
                .validate()
                .expect("near-match names and a non-leading segment must remain valid");
        }
    }

    #[test]
    fn monorepo_shape_error_names_field_without_secret() {
        const SECRET: &str = "fu04-shape-secret-token-value";
        let mut config = valid_config();
        config.git.push_tokens = vec![PushTokenConfig {
            name: "fu04".to_string(),
            token: SECRET.to_string(),
            paths: None,
        }];
        config.monorepo.root_dirs = vec!["third-party".to_string(), "a/b".to_string()];
        let err = config.validate().expect_err("invalid root dir").to_string();
        assert!(err.contains("monorepo.root_dirs[1]"), "{err}");
        assert!(!err.contains(SECRET), "{err}");
        assert!(!err.contains(&config.database.db_url), "{err}");
    }

    #[test]
    fn shipped_configs_pass_monorepo_shape() {
        for (name, raw) in SHIPPED_CONFIGS {
            let doc: Value = toml::from_str(raw).unwrap_or_else(|err| panic!("{name}: {err}"));
            let monorepo: MonoConfig = doc
                .get("monorepo")
                .unwrap_or_else(|| panic!("{name}: [monorepo] section"))
                .clone()
                .try_into()
                .unwrap_or_else(|err| panic!("{name}: [monorepo]: {err}"));
            validate_monorepo_path_shape(&monorepo.root_dirs, &monorepo.import_dir)
                .unwrap_or_else(|err| panic!("{name}: {err}"));
        }
    }

    #[test]
    fn monorepo_shipped_config_comments() {
        fn comment_block(name: &str, raw: &str, key: &str) -> String {
            let lines: Vec<&str> = raw.lines().collect();
            let index = lines
                .iter()
                .position(|line| line.starts_with(&format!("{key} =")))
                .unwrap_or_else(|| panic!("{name}: {key}"));
            let mut block: Vec<&str> = lines[..index]
                .iter()
                .rev()
                .take_while(|line| line.trim_start().starts_with('#'))
                .copied()
                .collect();
            block.reverse();
            block.join("\n")
        }

        for (name, raw) in SHIPPED_CONFIGS {
            let roots = comment_block(name, raw, "root_dirs");
            for phrase in ["单组件", "唯一", "'\\'", "NUL"] {
                assert!(
                    roots.contains(phrase),
                    "{name} root_dirs comment lacks {phrase}"
                );
            }
            let import = comment_block(name, raw, "import_dir");
            for phrase in ["import 优先", "root_dirs", "'\\'", "NUL", "'..'"] {
                assert!(
                    import.contains(phrase),
                    "{name} import_dir comment lacks {phrase}"
                );
            }
        }
    }

    #[test]
    fn config_validate_accepts_blake3_bootstrap_object_format() {
        let mut config = valid_config();
        config.monorepo.object_format = crate::config::MonoObjectFormat::Blake3;
        config
            .validate()
            .expect("blake3 is valid for bootstrap; normal service is a separate check");
        config
            .monorepo
            .ensure_normal_service_object_format()
            .expect("blake3 normal service is enabled for Libra/git-internal peers");
    }

    #[test]
    fn config_validate_accepts_valid_cedar_enforcement() {
        for mode in ["off", "shadow", "enforce"] {
            let mut config = valid_config();
            config.cedar.enforcement = mode.to_string();
            config
                .validate()
                .unwrap_or_else(|e| panic!("valid enforcement {mode:?} should pass: {e}"));
        }
    }

    #[test]
    fn config_validate_rejects_invalid_cedar_enforcement() {
        let mut config = valid_config();
        config.cedar.enforcement = "on".to_string();
        let err = config
            .validate()
            .expect_err("invalid enforcement should fail");
        assert!(err.to_string().contains("cedar.enforcement"));
    }

    #[test]
    fn config_validate_rejects_admin_anonymous_reserved_word() {
        let mut config = valid_config();
        config.monorepo.admin = vec!["User::\"__anonymous__\"".to_string()];
        let err = config
            .validate()
            .expect_err("reserved anonymous principal in admin should fail");
        assert!(err.to_string().contains("__anonymous__"));
    }

    #[test]
    fn k8s_readiness_pack_decode_absolute_unchanged() {
        let mut config = valid_config();
        config.pack.pack_decode_mem_size = "1G".into();
        validate_pack_config(&config.pack).unwrap();
        let absolute = PackConfig::get_size_from_str(&config.pack.pack_decode_mem_size, || {
            Err("absolute sizes must not probe capacity".into())
        });
        assert_eq!(absolute, Ok(1 << 30));
        for relative in ["25%", "0.25"] {
            assert_eq!(
                PackConfig::get_size_from_str(relative, || Ok(2048)),
                Ok(512)
            );
        }
    }

    #[test]
    fn config_validate_rejects_invalid_pack_settings() {
        let mut config = valid_config();
        config.pack.pack_decode_mem_size = "definitely-not-a-size".to_string();
        let err = config
            .validate()
            .expect_err("invalid pack decode memory size should fail");
        assert!(err.to_string().contains("pack.pack_decode_mem_size"));

        let mut config = valid_config();
        config.pack.pack_decode_disk_size = "0".to_string();
        let err = config
            .validate()
            .expect_err("zero pack decode disk size should fail");
        assert!(err.to_string().contains("pack.pack_decode_disk_size"));

        let mut config = valid_config();
        config.pack.pack_decode_cache_path = PathBuf::new();
        let err = config
            .validate()
            .expect_err("empty pack decode cache path should fail");
        assert!(err.to_string().contains("pack.pack_decode_cache_path"));

        let mut config = valid_config();
        config.pack.channel_message_size = 0;
        let err = config
            .validate()
            .expect_err("zero pack channel message size should fail");
        assert!(err.to_string().contains("pack.channel_message_size"));
    }

    #[test]
    fn config_validate_rejects_invalid_blame_settings() {
        let mut config = valid_config();
        config.blame.max_lines_threshold = 0;
        let err = config
            .validate()
            .expect_err("zero blame line threshold should fail");
        assert!(err.to_string().contains("blame.max_lines_threshold"));

        let mut config = valid_config();
        config.blame.max_size_threshold = "not-a-size".to_string();
        let err = config
            .validate()
            .expect_err("invalid blame size threshold should fail");
        assert!(err.to_string().contains("blame.max_size_threshold"));

        let mut config = valid_config();
        config.blame.default_chunk_size = 0;
        let err = config
            .validate()
            .expect_err("zero blame chunk size should fail");
        assert!(err.to_string().contains("blame.default_chunk_size"));

        let mut config = valid_config();
        config.blame.max_commits_in_memory = 0;
        let err = config
            .validate()
            .expect_err("zero blame commit limit should fail");
        assert!(err.to_string().contains("blame.max_commits_in_memory"));
    }

    #[test]
    fn k8s_readiness_log_format_unknown_rejected() {
        let mut config = valid_config();
        for format in ["", "JSON", "json ", "other-format"] {
            config.log.format = format.to_owned();
            let err = config.validate().expect_err("unknown log format");
            assert!(err.to_string().contains("log.format"));
            assert!(!err.to_string().contains("other-format"));
        }
        for format in ["text", "json"] {
            config.log.format = format.to_owned();
            config.validate().expect("valid log format");
        }
    }

    #[test]
    fn config_validate_rejects_unknown_log_level() {
        let mut config = valid_config();
        config.log.level = "verbose".to_string();

        let err = config.validate().expect_err("log level should fail");

        assert!(err.to_string().contains("log.level"));
    }

    #[test]
    fn config_validate_rejects_invalid_lfs_http_url() {
        let mut config = valid_config();
        config.lfs.ssh.http_url = "ftp://localhost:8000".to_string();

        let err = config.validate().expect_err("lfs url should fail");

        assert!(err.to_string().contains("lfs.ssh.http_url"));
    }

    #[test]
    fn config_validate_rejects_invalid_redis_url_scheme() {
        let mut config = valid_config();
        config.redis.url = "http://localhost:6379".to_string();

        let err = config.validate().expect_err("redis scheme should fail");

        assert!(err.to_string().contains("redis.url scheme"));
    }

    #[test]
    fn config_validate_accepts_redis_url_secret_ref_in_namespace() {
        let mut config = valid_config();
        config.redis.url = "vault://secret/config/test/redis/url#value".to_string();

        config
            .validate()
            .expect("redis.url secret ref in namespace should validate");
    }

    #[test]
    fn config_validate_rejects_redis_url_secret_ref_missing_field_suffix() {
        let mut config = valid_config();
        config.redis.url = "vault://secret/config/test/redis/url".to_string();

        let err = config
            .validate()
            .expect_err("redis.url SecretRef without #field should fail");
        let message = err.to_string();
        assert!(message.contains("redis.url"));
        assert!(message.contains("secret ref must include a #field suffix"));
    }

    #[test]
    fn config_validate_rejects_redis_url_secret_ref_outside_namespace() {
        let mut config = valid_config();
        config.redis.url = "vault://secret/config/test/mail/password#value".to_string();

        let err = config
            .validate()
            .expect_err("redis.url secret ref outside redis/url namespace should fail");

        assert!(err.to_string().contains("redis.url"));
        assert!(err.to_string().contains("redis/url"));
    }

    #[test]
    fn config_validate_rejects_invalid_buck_config() {
        let mut config = valid_config();
        config.buck = Some(BuckConfig {
            max_files: 0,
            ..Default::default()
        });

        let err = config.validate().expect_err("buck config should fail");

        assert!(err.to_string().contains("Invalid Buck configuration"));
        assert!(err.to_string().contains("max_files"));
    }

    fn pub_ep_cfg_config(public_endpoint_url: &str) -> Config {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3Compatible,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2".to_string(),
                access_key_id: "ak".to_string(),
                secret_access_key: "sk".to_string(),
                endpoint_url: "http://rustfs:9000".to_string(),
                public_endpoint_url: public_endpoint_url.to_string(),
            },
            ..Default::default()
        };
        config
    }

    fn pub_ep_cfg_error(public_endpoint_url: &str) -> String {
        pub_ep_cfg_config(public_endpoint_url)
            .validate()
            .expect_err("public_endpoint_url must be rejected")
            .to_string()
    }

    #[test]
    fn pub_ep_cfg_accepts_origin() {
        for value in [
            "http://127.0.0.1:29000",
            "https://s3.example.com/",
            "HTTP://127.0.0.1:29000",
            "http://[::1]:29000/",
        ] {
            let result = pub_ep_cfg_config(value).validate();
            assert!(result.is_ok(), "{value}: {result:?}");
        }
    }

    #[test]
    fn pub_ep_cfg_rejects_non_url() {
        for value in [
            "not-a-url",
            "http:/127.0.0.1:29000",
            "http:127.0.0.1:29000",
            " http://127.0.0.1:29000",
            "http://127.0.0.1:\t29000",
        ] {
            let err = pub_ep_cfg_error(value);
            assert!(
                err.contains("object_storage.s3.public_endpoint_url"),
                "{value}: {err}"
            );
        }
    }

    #[test]
    fn pub_ep_cfg_rejects_userinfo() {
        for value in [
            "http://user:secret@127.0.0.1:29000",
            "http://@127.0.0.1:29000",
            "http://:@127.0.0.1:29000",
        ] {
            let err = pub_ep_cfg_error(value);
            assert!(
                err.contains("must not contain credentials"),
                "{value}: {err}"
            );
            assert!(!err.contains('@'), "{value}: {err}");
        }
    }

    #[test]
    fn pub_ep_cfg_rejects_query() {
        let err = pub_ep_cfg_error("http://127.0.0.1:29000?x=1");
        assert!(err.contains("must not contain a query"), "{err}");
    }

    #[test]
    fn pub_ep_cfg_rejects_fragment() {
        let err = pub_ep_cfg_error("http://127.0.0.1:29000#f");
        assert!(err.contains("must not contain a fragment"), "{err}");
    }

    #[test]
    fn pub_ep_cfg_rejects_non_root_path() {
        for value in [
            "http://127.0.0.1:29000/prefix",
            "http://127.0.0.1:29000/prefix/..",
            "http://127.0.0.1:29000/.",
            "http://127.0.0.1:29000\\",
        ] {
            let err = pub_ep_cfg_error(value);
            assert!(err.contains("must not contain a path"), "{value}: {err}");
        }
    }

    #[test]
    fn pub_ep_cfg_sensitive_source_field() {
        assert!(is_sensitive_source_field_path(
            "object_storage.s3.public_endpoint_url"
        ));
    }

    #[test]
    fn config_validate_accepts_omitted_unused_object_storage_sections() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3Compatible,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2".to_string(),
                access_key_id: "ak".to_string(),
                secret_access_key: "sk".to_string(),
                endpoint_url: "http://127.0.0.1:9000".to_string(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };
        assert!(
            config.validate().is_ok(),
            "s3compatible needs only [object_storage.s3]"
        );

        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::Local,
            local: LocalConfig {
                root_dir: "/tmp/objects".to_string(),
            },
            ..Default::default()
        };
        assert!(
            config.validate().is_ok(),
            "local needs only [object_storage.local]"
        );

        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::Gcs,
            gcs: GcsConfig {
                bucket: "mega2".to_string(),
            },
            ..Default::default()
        };
        assert!(
            config.validate().is_ok(),
            "gcs needs only [object_storage.gcs]"
        );
    }

    #[test]
    fn config_validate_rejects_empty_local_object_storage_root() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::Local,
            local: LocalConfig {
                root_dir: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("local object storage root should fail");

        assert!(err.to_string().contains("object_storage.local.root_dir"));
    }

    #[test]
    fn config_validate_rejects_incomplete_s3_object_storage() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: String::new(),
                access_key_id: "key".to_string(),
                secret_access_key: "secret".to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("missing s3 bucket should fail");

        assert!(err.to_string().contains("object_storage.s3.bucket"));
    }

    #[test]
    fn config_validate_accepts_object_storage_secret_refs_under_required_namespace() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2-test".to_string(),
                access_key_id: "vault://secret/config/prod/object_storage/access_key_id#value"
                    .to_string(),
                secret_access_key:
                    "vault://secret/config/prod/object_storage/secret_access_key#value".to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        config
            .validate()
            .expect("object storage SecretRefs under required namespace should validate");
    }

    #[test]
    fn config_validate_rejects_object_storage_secret_refs_outside_required_namespace() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2-test".to_string(),
                access_key_id: "vault://secret/config/prod/object-storage/access#value".to_string(),
                secret_access_key: "secret".to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("object storage SecretRef outside required namespace should fail");
        let message = err.to_string();

        assert!(message.contains("object_storage.s3.access_key_id"));
        assert!(message.contains("value is redacted"));
        assert!(!message.contains("config/prod/object-storage/access"));
        assert!(!message.contains("#value"));
    }

    #[test]
    fn config_validate_rejects_object_storage_secret_access_key_outside_required_namespace() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mega2-test".to_string(),
                access_key_id: "AKIA-example".to_string(),
                secret_access_key: "vault://secret/config/prod/mail/password#value".to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("object storage secret access key outside required namespace should fail");
        let message = err.to_string();

        assert!(message.contains("object_storage.s3.secret_access_key"));
        assert!(message.contains("value is redacted"));
        assert!(!message.contains("config/prod/mail/password"));
        assert!(!message.contains("#value"));
    }

    #[test]
    fn config_validate_rejects_s3_compatible_without_endpoint() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3Compatible,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mono".to_string(),
                access_key_id: "key".to_string(),
                secret_access_key: "secret".to_string(),
                endpoint_url: String::new(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("missing s3-compatible endpoint should fail");

        assert!(err.to_string().contains("object_storage.s3.endpoint_url"));
    }

    #[test]
    fn config_validate_accepts_complete_s3_compatible_object_storage() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::S3Compatible,
            s3: S3Config {
                region: "us-east-1".to_string(),
                bucket: "mono".to_string(),
                access_key_id: "key".to_string(),
                secret_access_key: "secret".to_string(),
                endpoint_url: "http://localhost:9000".to_string(),
                public_endpoint_url: String::new(),
            },
            ..Default::default()
        };

        config
            .validate()
            .expect("complete s3-compatible config should validate");
    }

    #[test]
    fn config_validate_rejects_incomplete_gcs_object_storage() {
        let mut config = valid_config();
        config.object_storage = ObjectStorageConfig {
            storage_type: ObjectStorageBackend::Gcs,
            gcs: GcsConfig {
                bucket: String::new(),
            },
            ..Default::default()
        };

        let err = config
            .validate()
            .expect_err("missing gcs bucket should fail");

        assert!(err.to_string().contains("object_storage.gcs.bucket"));
    }

    #[test]
    fn config_validate_rejects_invalid_artifact_gc_settings() {
        let mut config = valid_config();
        config.artifacts_gc.interval_secs = 0;
        let err = config
            .validate()
            .expect_err("zero artifact gc interval should fail");
        assert!(err.to_string().contains("artifacts_gc.interval_secs"));

        let mut config = valid_config();
        config.artifacts_gc.batch_limit = 0;
        let err = config
            .validate()
            .expect_err("zero artifact gc batch limit should fail");
        assert!(err.to_string().contains("artifacts_gc.batch_limit"));
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_sidebar_section() {
        let value = toml::from_str::<Value>(
            r#"
            [sidebar]
            default_items = [
                { public_id = "home", label = "Home", href = "/posts", order_index = 0 },
            ]
            "#,
        )
        .unwrap();

        let err = reject_unknown_fields(&value).expect_err("removed [sidebar] must fail closed");
        assert!(err.to_string().contains("sidebar"), "{}", err);
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_orion_sections() {
        let value = toml::from_str::<Value>(
            r#"
            [build]
            enable_build = true
            orion_server = "https://orion.example.test"

            [orion_server]
            port = 8004
            "#,
        )
        .unwrap();

        let err = reject_unknown_fields(&value)
            .expect_err("removed [build]/[orion_server] must fail closed");
        let message = err.to_string();
        assert!(message.contains("build"), "{message}");
        assert!(message.contains("orion_server"), "{message}");
    }

    #[test]
    fn ci_checks_config_defaults_bounds_and_secret_validation_fail_closed() {
        let mut config = valid_config();
        assert!(!config.ci_checks.enabled);
        assert!(config.ci_checks.hmac_secret.is_none());
        assert_eq!(config.ci_checks.max_skew_secs, 300);
        assert_eq!(config.ci_checks.nonce_retention_secs, 604_800);
        config.validate().expect("default disabled ci_checks valid");

        // Receiver replay retention lower bound (< 7d) rejected even when disabled.
        config.ci_checks.nonce_retention_secs = 604_799;
        let err = config
            .validate()
            .expect_err("nonce_retention_secs < 604800 must fail closed");
        assert!(err.to_string().contains("nonce_retention_secs"), "{err}");
        config.ci_checks.nonce_retention_secs = 604_800;

        // Zero skew rejected.
        config.ci_checks.max_skew_secs = 0;
        let err = config
            .validate()
            .expect_err("max_skew_secs == 0 must fail closed");
        assert!(err.to_string().contains("max_skew_secs"), "{err}");
        config.ci_checks.max_skew_secs = 300;

        // Enabled without secret rejected.
        config.ci_checks.enabled = true;
        let err = config
            .validate()
            .expect_err("enabled ci_checks without hmac_secret must fail closed");
        assert!(err.to_string().contains("ci_checks.hmac_secret"), "{err}");

        // Enabled with < 32 byte secret rejected without leaking secret value.
        let short_secret = "too-short-ci-secret-31-bytes-xx";
        assert_eq!(short_secret.len(), 31);
        config.ci_checks.hmac_secret = Some(crate::config::secret::SecretString::new(short_secret));
        let err = config
            .validate()
            .expect_err("31-byte hmac_secret must fail closed");
        let msg = err.to_string();
        assert!(msg.contains("at least 32 bytes"), "{msg}");
        assert!(
            !msg.contains(short_secret),
            "validation error must never leak hmac_secret: {msg}"
        );

        // Enabled with 32-byte secret passes.
        config.ci_checks.hmac_secret = Some(crate::config::secret::SecretString::new(
            "0123456789abcdef0123456789abcdef",
        ));
        config
            .validate()
            .expect("enabled ci_checks with 32-byte secret must pass");

        // Known fields & sensitive path registration.
        assert!(known_fields("").unwrap().contains(&"ci_checks"));
        assert_eq!(
            known_fields("ci_checks").unwrap(),
            &[
                "enabled",
                "hmac_secret",
                "max_skew_secs",
                "nonce_retention_secs"
            ]
        );
        assert!(is_sensitive_source_field_path("ci_checks.hmac_secret"));

        // Unknown field under [ci_checks] rejected.
        let unknown = toml::from_str::<Value>(
            r#"
            [ci_checks]
            enabled = false
            rogue_key = true
            "#,
        )
        .unwrap();
        let err = reject_unknown_fields(&unknown).expect_err("unknown ci_checks key must fail");
        assert!(err.to_string().contains("ci_checks.rogue_key"), "{err}");
    }

    #[test]
    fn webhook_delivery_config_enforces_hard_bounds_and_rejects_wildcard_and_metadata_cidrs() {
        let mut config = valid_config();
        assert!(!config.webhook_delivery.allow_http);
        assert!(!config.webhook_delivery.allow_loopback);
        assert!(config.webhook_delivery.allowed_private_cidrs.is_empty());
        assert_eq!(config.webhook_delivery.total_deadline_secs, 60);
        assert_eq!(config.webhook_delivery.outbox_lease_secs, 90);
        assert_eq!(config.webhook_delivery.max_in_flight, 4);
        assert_eq!(config.webhook_delivery.max_redrive_age_secs, 604_800);
        config.validate().expect("default webhook_delivery valid");

        // max_redrive_age_secs bounds [3600, 604800].
        for bad in [0, 3_599, 604_801] {
            config.webhook_delivery.max_redrive_age_secs = bad;
            let err = config
                .validate()
                .expect_err("out-of-range max_redrive_age_secs must fail");
            assert!(err.to_string().contains("max_redrive_age_secs"), "{err}");
        }
        config.webhook_delivery.max_redrive_age_secs = 3_600;
        config.validate().expect("min redrive age valid");
        config.webhook_delivery.max_redrive_age_secs = 604_800;

        // total_deadline_secs bounds [5, 60].
        for bad in [0, 4, 61] {
            config.webhook_delivery.total_deadline_secs = bad;
            config.webhook_delivery.outbox_lease_secs = bad + 30;
            let err = config
                .validate()
                .expect_err("out-of-range total_deadline_secs must fail");
            assert!(err.to_string().contains("total_deadline_secs"), "{err}");
        }
        config.webhook_delivery.total_deadline_secs = 5;
        config.webhook_delivery.outbox_lease_secs = 35;
        config.validate().expect("min deadline + 30 lease valid");

        // outbox_lease_secs >= total_deadline_secs + 30.
        config.webhook_delivery.total_deadline_secs = 60;
        config.webhook_delivery.outbox_lease_secs = 89;
        let err = config
            .validate()
            .expect_err("lease < deadline + 30 must fail");
        assert!(err.to_string().contains("outbox_lease_secs"), "{err}");
        config.webhook_delivery.outbox_lease_secs = 90;

        // max_in_flight bounds [1, 16].
        for bad in [0, 17] {
            config.webhook_delivery.max_in_flight = bad;
            let err = config
                .validate()
                .expect_err("out-of-range max_in_flight must fail");
            assert!(err.to_string().contains("max_in_flight"), "{err}");
        }
        config.webhook_delivery.max_in_flight = 1;
        config.validate().expect("max_in_flight = 1 valid");
        config.webhook_delivery.max_in_flight = 16;
        config.validate().expect("max_in_flight = 16 valid");
        config.webhook_delivery.max_in_flight = 4;

        // Wildcard CIDRs rejected.
        for wildcard in ["0.0.0.0/0", "::/0"] {
            config.webhook_delivery.allowed_private_cidrs = vec![wildcard.to_string()];
            let err = config
                .validate()
                .expect_err("wildcard CIDR must be rejected");
            assert!(err.to_string().contains("wildcard"), "{err}");
        }

        // Cloud metadata CIDRs (exact, subnet, supernet, and IPv4-mapped IPv6) rejected.
        for metadata in [
            "169.254.0.0/16",
            "169.254.169.254/32",
            "169.254.0.0/15",
            "169.0.0.0/8",
            "128.0.0.0/1",
            "::ffff:169.254.0.0/112",
            "::ffff:169.254.169.254/128",
        ] {
            config.webhook_delivery.allowed_private_cidrs = vec![metadata.to_string()];
            let err = config
                .validate()
                .expect_err("metadata-overlapping CIDR must be rejected");
            assert!(err.to_string().contains("169.254.0.0/16"), "{err}");
        }

        // Malformed CIDRs rejected.
        for bad_cidr in ["not-a-cidr", "10.0.0.0/33", "fc00::/129", "10.0.0.1"] {
            config.webhook_delivery.allowed_private_cidrs = vec![bad_cidr.to_string()];
            assert!(
                config.validate().is_err(),
                "malformed CIDR '{bad_cidr}' must be rejected"
            );
        }

        // Legitimate private/Docker CIDRs accepted.
        config.webhook_delivery.allowed_private_cidrs = vec![
            "10.0.0.0/8".to_string(),
            "172.16.0.0/12".to_string(),
            "192.168.0.0/16".to_string(),
            "fd00::/8".to_string(),
        ];
        config
            .validate()
            .expect("legitimate private CIDRs must pass");

        // Known fields & unknown key rejection.
        assert!(known_fields("").unwrap().contains(&"webhook_delivery"));
        assert_eq!(
            known_fields("webhook_delivery").unwrap(),
            &[
                "allow_http",
                "allow_loopback",
                "allowed_private_cidrs",
                "total_deadline_secs",
                "outbox_lease_secs",
                "max_in_flight",
                "max_redrive_age_secs",
            ]
        );
        let unknown = toml::from_str::<Value>(
            r#"
            [webhook_delivery]
            bogus = 1
            "#,
        )
        .unwrap();
        let err =
            reject_unknown_fields(&unknown).expect_err("unknown webhook_delivery key must fail");
        assert!(err.to_string().contains("webhook_delivery.bogus"), "{err}");
    }

    #[test]
    fn source_diagnostics_redacts_notification_secret_ref_values() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        let profile_path = temp_dir.path().join("config.prod.toml");
        std::fs::write(
            &config_path,
            r#"
            [notification.webhook]
            enabled = true
            url = "https://hooks.example.test/webhook"
            token_ref = "vault://secret/config/base/notification/webhook/token#value"
            "#,
        )
        .expect("write base config");
        std::fs::write(
            &profile_path,
            r#"
            [notification.webhook]
            token_ref = "vault://secret/config/prod/notification/webhook/token#value"
            "#,
        )
        .expect("write profile config");

        let diagnostics = collect_source_diagnostics_from_keys(
            Some(&config_path),
            Some(&profile_path),
            ["MEGA_NOTIFICATION__WEBHOOK__TOKEN_REF"],
        )
        .expect("diagnostics should collect");
        let source_fields = diagnostics
            .source_fields
            .iter()
            .map(|source_field| source_field.message.as_str())
            .collect::<Vec<_>>();
        let source_text = source_fields.join("\n");
        let overrides = diagnostics
            .source_overrides
            .iter()
            .map(|source_override| source_override.message.as_str())
            .collect::<Vec<_>>();
        let override_text = overrides.join("\n");

        assert!(
            source_fields.iter().any(|message| {
                message.contains("notification.webhook.token_ref") && message.contains("base file")
            }),
            "missing webhook token_ref base field: {source_text}"
        );
        assert!(
            override_text.contains("notification.webhook.token_ref")
                && override_text.contains("profile file")
                && override_text.contains("base file"),
            "missing webhook token_ref override: {override_text}"
        );
        assert!(
            source_text.contains("sensitive values are omitted"),
            "notification SecretRef fields should be marked sensitive: {source_text}"
        );
        assert!(
            !source_text.contains("vault://secret/"),
            "source diagnostics leaked notification SecretRef URI: {source_text}"
        );
        assert!(
            !source_text.contains("config/base/notification/webhook/token"),
            "source diagnostics leaked notification webhook token path: {source_text}"
        );
        assert!(!source_text.contains("#value"));
    }

    #[test]
    fn source_diagnostics_collects_array_element_field_paths() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        let profile_path = temp_dir.path().join("config.prod.toml");
        std::fs::write(
            &config_path,
            r#"
            [git]
            push_auth = "token"
            [[git.push_tokens]]
            name = "ci"
            token = "base-token"
            paths = ["/project"]
            "#,
        )
        .expect("write base config");
        std::fs::write(
            &profile_path,
            r#"
            [git]
            push_auth = "token"
            [[git.push_tokens]]
            name = "ci"
            token = "profile-token"
            paths = ["/project"]
            [[git.push_tokens]]
            name = "bot"
            token = "bot-token"
            "#,
        )
        .expect("write profile config");

        let diagnostics = collect_source_diagnostics_from_keys::<_, &str>(
            Some(&config_path),
            Some(&profile_path),
            [],
        )
        .expect("diagnostics should collect");

        let fields = diagnostics
            .source_fields
            .iter()
            .map(|source_field| source_field.field_path.as_str())
            .collect::<Vec<_>>();
        let overrides = diagnostics
            .source_overrides
            .iter()
            .map(|source_override| source_override.field_path.as_str())
            .collect::<Vec<_>>();

        // Per-element paths are now reported in addition to the whole-array path.
        assert!(fields.contains(&"git.push_tokens[0].name"));
        assert!(fields.contains(&"git.push_tokens[0].token"));
        assert!(fields.contains(&"git.push_tokens[0].paths"));
        assert!(fields.contains(&"git.push_tokens[1].name"));
        assert!(fields.contains(&"git.push_tokens[1].token"));
        assert!(fields.contains(&"git.push_tokens"));

        // The first element's token is overridden by the profile.
        assert!(overrides.contains(&"git.push_tokens[0].token"));

        // Array-replace note applies to element paths too.
        assert!(diagnostics.source_overrides.iter().any(|source_override| {
            source_override.field_path == "git.push_tokens[0].token"
                && source_override
                    .message
                    .contains("arrays replace lower-precedence values rather than append")
        }));
    }

    /// Canonical "complete cross-source/profile matrix" lock-in: a single field
    /// present in ALL THREE sources (base file, profile file, and a `MEGA_*` env
    /// override) must be attributed in the source-field graph at every source AND
    /// produce the full override chain (profile overrides base, env overrides
    /// profile), with no values leaked (config.md stage 4 source diagnostics).
    #[test]
    fn source_diagnostics_full_cross_source_matrix_for_single_field() {
        let temp_dir = tempfile::tempdir().expect("temp dir");
        let config_path = temp_dir.path().join("config.toml");
        let profile_path = temp_dir.path().join("config.prod.toml");
        // Distinctive sentinel values so the no-leak assertion cannot false-match
        // (source diagnostics read raw TOML and never validate the value).
        std::fs::write(
            &config_path,
            r#"
            [log]
            level = "base-sentinel-value"
            "#,
        )
        .expect("write base config");
        std::fs::write(
            &profile_path,
            r#"
            [log]
            level = "profile-sentinel-value"
            "#,
        )
        .expect("write profile config");

        let diagnostics = collect_source_diagnostics_from_keys(
            Some(&config_path),
            Some(&profile_path),
            ["MEGA_LOG__LEVEL"],
        )
        .expect("diagnostics should collect");

        // Source-field graph: log.level attributed at base, profile, AND env.
        let field_messages = diagnostics
            .source_fields
            .iter()
            .filter(|field| field.field_path == "log.level")
            .map(|field| field.message.as_str())
            .collect::<Vec<_>>();
        assert!(field_messages.iter().any(|m| m.contains("base file")));
        assert!(field_messages.iter().any(|m| m.contains("profile file")));
        assert!(field_messages.iter().any(|m| m.contains("MEGA_LOG__LEVEL")));

        // Override chain: profile overrides base, env overrides profile.
        let override_messages = diagnostics
            .source_overrides
            .iter()
            .filter(|over| over.field_path == "log.level")
            .map(|over| over.message.as_str())
            .collect::<Vec<_>>();
        assert!(override_messages.iter().any(|m| {
            m.contains("profile file") && m.contains("base file") && !m.contains("environment")
        }));
        assert!(
            override_messages
                .iter()
                .any(|m| m.contains("MEGA_LOG__LEVEL") && m.contains("profile file"))
        );

        // No raw values leak anywhere in the diagnostics.
        let all_text = format!(
            "{}\n{}",
            field_messages.join("\n"),
            override_messages.join("\n")
        );
        assert!(!all_text.contains("base-sentinel-value"));
        assert!(!all_text.contains("profile-sentinel-value"));
    }

    #[test]
    fn known_config_field_path_accepts_nested_fields_and_rejects_orphans() {
        assert!(is_known_field_path("database.db_url"));
        assert!(!is_known_field_path("database.db_path"));
        assert!(!is_known_field_path("sidebar.default_items"));
        assert!(is_known_field_path("object_storage.s3.access_key_id"));
        assert!(is_known_field_path("git.push_tokens.name"));
        assert!(is_known_field_path("notification.enabled"));
        assert!(!is_known_field_path(&format!(
            "notification.{}",
            ["default_", "delivery_mode"].concat()
        )));
        assert!(!is_known_field_path(&format!(
            "notification.{}",
            ["default_", "locale"].concat()
        )));
        assert!(!is_known_field_path("database.db_url.extra"));
        assert!(!is_known_field_path("database.typo"));
        assert!(!is_known_field_path("unknown.value"));
        assert!(is_known_field_path("oauth.allowed_cors_origins"));
        assert!(is_known_field_path("oauth.website_api_base_url"));
        assert!(is_known_field_path("oauth.session_cookie_names"));
        assert!(!is_known_field_path("notification.typo"));
    }

    #[test]
    fn notification_section_is_recognized_and_validates_fields() {
        let value = toml::from_str::<Value>(
            r#"
            [notification]
            enabled = true
            typo = true
            "#,
        )
        .unwrap();

        let fields = known_unconsumed_fields(&value)
            .into_iter()
            .map(|warning| warning.field_path)
            .collect::<Vec<_>>();

        // A valid [notification] section must not be flagged as unknown ...
        assert!(!fields.iter().any(|f| f == "notification"));
        assert!(!fields.iter().any(|f| f == "notification.enabled"));
        // ... but an unknown field inside it still is.
        assert!(fields.iter().any(|f| f == "notification.typo"));
    }

    #[test]
    fn vault_audit_section_is_recognized_and_validates_fields() {
        let value = toml::from_str::<Value>(
            r#"
            [vault.audit]
            enabled = true
            typo = true
            "#,
        )
        .unwrap();

        let fields = known_unconsumed_fields(&value)
            .into_iter()
            .map(|warning| warning.field_path)
            .collect::<Vec<_>>();

        // A valid [vault.audit] section and its `enabled` field must not be flagged ...
        assert!(!fields.iter().any(|f| f == "vault"));
        assert!(!fields.iter().any(|f| f == "vault.audit"));
        assert!(!fields.iter().any(|f| f == "vault.audit.enabled"));
        // ... but an unknown field inside it still is.
        assert!(fields.iter().any(|f| f == "vault.audit.typo"));
    }

    #[test]
    fn config_init_template_has_no_unconsumed_fields() {
        let rendered = config_init_template(Path::new("/tmp/mega2"));
        let value = toml::from_str::<Value>(&rendered).unwrap();

        assert!(known_unconsumed_fields(&value).is_empty());
    }

    #[test]
    fn reject_unknown_fields_accepts_monorepo_push_policy() {
        let value = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"
            [database]
            db_url = "postgres://localhost:5432/mono"
            [monorepo]
            import_dir = "/third-party"
            admin = ["admin"]
            root_dirs = ["project"]
            push_policy = "trunk"
            "#,
        )
        .unwrap();
        assert!(reject_unknown_fields(&value).is_ok());
    }

    #[test]
    fn reject_unknown_fields_accepts_oci_enabled() {
        let value = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"
            [database]
            db_url = "postgres://localhost:5432/mono"
            [monorepo]
            import_dir = "/third-party"
            admin = ["admin"]
            root_dirs = ["project"]
            [oci]
            enabled = true
            "#,
        )
        .unwrap();
        assert!(reject_unknown_fields(&value).is_ok());
    }

    #[test]
    fn reject_unknown_fields_rejects_unknown_agent_capture_key() {
        assert!(
            known_fields("")
                .expect("root schema")
                .contains(&"agent_capture")
        );
        let value = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"
            [database]
            db_url = "postgres://localhost:5432/mono"
            [monorepo]
            import_dir = "/third-party"
            admin = ["admin"]
            root_dirs = ["project"]
            [agent_capture]
            unexpected = true
            "#,
        )
        .unwrap();
        let err =
            reject_unknown_fields(&value).expect_err("unknown agent_capture key must fail closed");
        assert!(err.to_string().contains("unexpected"), "{err}");
    }

    #[test]
    fn reject_unknown_fields_rejects_unknown_monorepo_key() {
        let value = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"
            [database]
            db_url = "postgres://localhost:5432/mono"
            [monorepo]
            import_dir = "/third-party"
            admin = ["admin"]
            root_dirs = ["project"]
            leftover_writer = "queue"
            "#,
        )
        .unwrap();
        let err = reject_unknown_fields(&value).expect_err("unknown monorepo key");
        assert!(err.to_string().contains("leftover_writer"), "{err}");
    }

    #[test]
    fn reject_unknown_fields_rejects_typo_fields() {
        let value = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"
            unknown_root = true

            [database]
            db_url = "postgres://localhost:5432/mono"
            typo = true

            [object_storage.s3]
            unexpected = true

            [[git.push_tokens]]
            name = "ci"
            token = "x"
            unexpected = true
            "#,
        )
        .unwrap();

        let err = reject_unknown_fields(&value).expect_err("should reject unknown fields");
        let message = err.to_string();
        assert!(message.contains("unknown_root"));
        assert!(message.contains("database.typo"));
        assert!(message.contains("object_storage.s3.unexpected"));
        assert!(message.contains("git.push_tokens[0].unexpected"));
    }

    #[test]
    fn reject_unknown_fields_rejects_removed_database_db_path() {
        let value = toml::from_str::<Value>(
            r#"
            [database]
            db_type = "postgres"
            db_path = ""
            db_url = "postgres://localhost:5432/mono"
            "#,
        )
        .unwrap();

        let err =
            reject_unknown_fields(&value).expect_err("removed database.db_path must fail closed");
        assert!(err.to_string().contains("database.db_path"), "{}", err);
    }

    #[test]
    fn reject_unknown_fields_rejects_legacy_oauth_keys() {
        let legacy_key = ["campsite", "api", "domain"].join("_");
        let legacy = toml::from_str::<Value>(&format!(
            r#"
            base_dir = "/tmp"

            [oauth]
            {legacy_key} = "http://example.test"
            website_api_base_url = "http://127.0.0.1:17001"
            "#
        ))
        .unwrap();
        let err = reject_unknown_fields(&legacy).expect_err("legacy oauth keys should fail");
        assert!(err.to_string().contains(&format!("oauth.{legacy_key}")));
    }

    #[test]
    fn reject_unknown_fields_accepts_known_oauth_keys_but_rejects_unknown_ones() {
        let ok = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"

            [oauth]
            website_api_base_url = "http://127.0.0.1:17001"
            allowed_cors_origins = ["http://example.test"]
            "#,
        )
        .unwrap();
        assert!(reject_unknown_fields(&ok).is_ok());

        // A truly unknown key under [oauth] is a hard error now that the section
        // is validated like any other.
        let bad = toml::from_str::<Value>(
            r#"
            base_dir = "/tmp"

            [oauth]
            totally_unknown_key = "x"
            "#,
        )
        .unwrap();
        assert!(reject_unknown_fields(&bad).is_err());
    }

    fn storage_only_none() -> Config {
        let mut config = valid_config();
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.git.push_auth = Some(PushAuth::None);
        config.git.ssh_receive_pack = Some(false);
        config.cedar.enforcement = "off".to_string();
        config
    }

    fn storage_only_token() -> Config {
        let mut config = storage_only_none();
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![PushTokenConfig {
            name: "ops".to_string(),
            token: "literal-for-tests".to_string(),
            paths: None,
        }];
        config
    }

    fn sample_target() -> StorageEventsTargetConfig {
        StorageEventsTargetConfig {
            id: "ops-main".to_string(),
            url: "https://events.example.invalid/ingest".to_string(),
            secret_ref: "vault://secret/config/example/storage_events/targets/ops-main/hmac#value"
                .to_string(),
            events: vec!["repo.push".to_string()],
            git_paths: Vec::new(),
            oci_repositories: Vec::new(),
            lfs_paths: Vec::new(),
            include_unscoped_lfs: false,
        }
    }

    #[test]
    fn storage_events_validation_matrix() {
        let review = valid_config();
        assert!(!review.storage_events.enabled);
        assert!(review.storage_events.targets.is_empty());
        assert_eq!(review.storage_events.max_in_flight, 16);
        assert_eq!(review.storage_events.connect_timeout_seconds, 2);
        assert_eq!(review.storage_events.request_timeout_seconds, 5);
        assert_eq!(review.storage_events.shutdown_grace_seconds, 5);
        review
            .validate()
            .expect("unconfigured storage_events is disabled and valid");

        let mut token = storage_only_token();
        token.storage_events.enabled = true;
        token.storage_events.installation_id = Some("prod-primary-01".to_string());
        token
            .validate()
            .expect("storage-only token may enable storage_events with empty targets");

        let mut none = storage_only_none();
        none.storage_events.enabled = true;
        none.storage_events.installation_id = Some("prod-primary-01".to_string());
        none.storage_events.targets = vec![sample_target()];
        none.validate()
            .expect("storage-only none may enable storage_events");

        let mut review_enabled = valid_config();
        review_enabled.storage_events.enabled = true;
        review_enabled.storage_events.installation_id = Some("prod-primary-01".to_string());
        let err = review_enabled
            .validate()
            .expect_err("review morphology must reject enabled storage_events");
        assert!(err.to_string().contains("[storage_events]"), "{err}");
        assert!(err.to_string().contains("storage-only"), "{err}");

        let mut missing_install = storage_only_none();
        missing_install.storage_events.enabled = true;
        let err = missing_install
            .validate()
            .expect_err("enabled storage_events requires installation_id");
        assert!(err.to_string().contains("installation_id"), "{err}");

        let mut duplicate = valid_config();
        duplicate.storage_events.targets = vec![sample_target(), sample_target()];
        let err = duplicate
            .validate()
            .expect_err("duplicate target ids fail even when disabled");
        assert!(err.to_string().contains("duplicated"), "{err}");

        let mut empty_events = valid_config();
        let mut target = sample_target();
        target.events.clear();
        empty_events.storage_events.targets = vec![target];
        let err = empty_events
            .validate()
            .expect_err("empty events list is rejected when disabled");
        assert!(err.to_string().contains("events"), "{err}");

        // WH-14 / ADR-WH-03: the drain grace is bounded. `0` (abort at once)
        // and `10` (the ceiling) are legal; anything above it is not, and the
        // bound holds in the disabled morphology too.
        for grace in [0, 5, 10] {
            let mut bounded = valid_config();
            bounded.storage_events.shutdown_grace_seconds = grace;
            bounded
                .validate()
                .unwrap_or_else(|err| panic!("shutdown_grace_seconds {grace} is in range: {err}"));
        }
        for grace in [11, 3600] {
            let mut unbounded = valid_config();
            unbounded.storage_events.shutdown_grace_seconds = grace;
            let err = unbounded
                .validate()
                .expect_err("shutdown_grace_seconds above the ceiling is rejected");
            assert!(
                err.to_string().contains("shutdown_grace_seconds"),
                "diagnostic must name the field: {err}"
            );
        }
        let mut enabled_unbounded = storage_only_none();
        enabled_unbounded.storage_events.enabled = true;
        enabled_unbounded.storage_events.installation_id = Some("prod-primary-01".to_string());
        enabled_unbounded.storage_events.shutdown_grace_seconds = 11;
        let err = enabled_unbounded
            .validate()
            .expect_err("enabled storage_events also bounds the grace");
        assert!(err.to_string().contains("shutdown_grace_seconds"), "{err}");
    }

    #[test]
    fn storage_events_transport_config() {
        crate::config::validate::validate_storage_events_target_url(
            "https://events.example.invalid/ingest",
        )
        .expect("https without userinfo/query/fragment");

        let err = crate::config::validate::validate_storage_events_target_url(
            "http://events.example.invalid/ingest",
        )
        .expect_err("http");
        assert!(err.to_string().contains("https"), "{err}");

        let err = crate::config::validate::validate_storage_events_target_url(
            "https://user:pass@events.example.invalid/ingest",
        )
        .expect_err("userinfo");
        assert!(err.to_string().contains("userinfo"), "{err}");

        let err = crate::config::validate::validate_storage_events_target_url(
            "https://events.example.invalid/ingest?x=1",
        )
        .expect_err("query");
        assert!(err.to_string().contains("query"), "{err}");

        let err = crate::config::validate::validate_storage_events_target_url(
            "https://events.example.invalid/ingest#frag",
        )
        .expect_err("fragment");
        assert!(err.to_string().contains("fragment"), "{err}");

        let mut config = valid_config();
        config.storage_events.connect_timeout_seconds = 0;
        let err = config.validate().expect_err("connect timeout lower bound");
        assert!(err.to_string().contains("connect_timeout_seconds"), "{err}");

        let mut config = valid_config();
        config.storage_events.connect_timeout_seconds = 6;
        let err = config.validate().expect_err("connect timeout upper bound");
        assert!(err.to_string().contains("connect_timeout_seconds"), "{err}");

        let mut config = valid_config();
        config.storage_events.request_timeout_seconds = 0;
        let err = config.validate().expect_err("request timeout lower bound");
        assert!(err.to_string().contains("request_timeout_seconds"), "{err}");

        let mut config = valid_config();
        config.storage_events.request_timeout_seconds = 11;
        let err = config.validate().expect_err("request timeout upper bound");
        assert!(err.to_string().contains("request_timeout_seconds"), "{err}");

        let mut config = valid_config();
        config.storage_events.targets = vec![StorageEventsTargetConfig {
            id: "ops-main".to_string(),
            url: "http://events.example.invalid/ingest".to_string(),
            secret_ref: "vault://secret/config/example/storage_events/targets/ops-main/hmac#value"
                .to_string(),
            events: vec!["repo.push".to_string()],
            git_paths: Vec::new(),
            oci_repositories: Vec::new(),
            lfs_paths: Vec::new(),
            include_unscoped_lfs: false,
        }];
        let err = config
            .validate()
            .expect_err("disabled still rejects illegal URL shape");
        assert!(err.to_string().contains("https"), "{err}");
    }

    #[test]
    fn storage_events_filter_limits() {
        let mut config = valid_config();
        let mut target = sample_target();
        target.events = vec!["not.an.event".to_string()];
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("unknown event literal");
        assert!(err.to_string().contains("unknown literal"), "{err}");

        let mut config = valid_config();
        let mut target = sample_target();
        target.events = vec!["repo.push".to_string(), "repo.push".to_string()];
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("duplicate event");
        assert!(err.to_string().contains("duplicate"), "{err}");

        let mut config = valid_config();
        let mut target = sample_target();
        target.git_paths = vec!["/team/../a".to_string()];
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("non-canonical git path");
        assert!(err.to_string().contains("canonical"), "{err}");

        let mut config = valid_config();
        let mut target = sample_target();
        target.git_paths = vec!["x".repeat(257)];
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("filter item too long");
        assert!(err.to_string().contains("1..=256"), "{err}");

        let mut config = valid_config();
        let mut target = sample_target();
        target.git_paths = (0..65).map(|i| format!("/p{i}")).collect();
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("too many filter items");
        assert!(err.to_string().contains("at most 64"), "{err}");

        // WH-14 / ADR-WH-01: `oci_repositories` uses the same canonical
        // `remoteName` rule as the inbound `/v2` router — a name the router
        // would reject can never match, so it is a dead subscription.
        let mut config = valid_config();
        let mut target = sample_target();
        target.oci_repositories = vec![
            "team/image".to_string(),
            "team/foo.bar".to_string(),
            "team/foo_bar".to_string(),
            "team/foo__bar".to_string(),
            "team/foo--bar".to_string(),
            "single".to_string(),
        ];
        config.storage_events.targets = vec![target];
        config
            .validate()
            .expect("canonical distribution remoteNames are accepted");

        // The shared count/byte-size limits must still fire under the new
        // `FilterKind::OciRepository` arm, not just under `Path`.
        let mut config = valid_config();
        let mut target = sample_target();
        target.oci_repositories = vec!["a".repeat(257)];
        config.storage_events.targets = vec![target];
        let err = config
            .validate()
            .expect_err("oci filter item longer than 256 bytes");
        assert!(err.to_string().contains("oci_repositories"), "{err}");
        assert!(err.to_string().contains("1..=256"), "{err}");

        let mut config = valid_config();
        let mut target = sample_target();
        target.oci_repositories = (0..65).map(|i| format!("team/image{i}")).collect();
        config.storage_events.targets = vec![target];
        let err = config.validate().expect_err("too many oci filter items");
        assert!(err.to_string().contains("oci_repositories"), "{err}");
        assert!(err.to_string().contains("at most 64"), "{err}");

        for invalid in [
            "Team/Image",
            "team/../image",
            "/team/image",
            "team/image/",
            "team//image",
            "team/image.",
            "team/image__",
        ] {
            let mut config = valid_config();
            let mut target = sample_target();
            target.oci_repositories = vec![invalid.to_string()];
            config.storage_events.targets = vec![target];
            let err = match config.validate() {
                Ok(()) => panic!("{invalid:?} is not a valid remoteName and must be rejected"),
                Err(err) => err,
            };
            assert!(
                err.to_string().contains("oci_repositories"),
                "diagnostic must name the field for {invalid:?}: {err}"
            );
            assert!(
                err.to_string().contains("OCI repository name"),
                "diagnostic must name the rule for {invalid:?}: {err}"
            );
        }

        let mut config = valid_config();
        config.storage_events.targets = (0..17)
            .map(|i| {
                let mut target = sample_target();
                target.id = format!("t{i}");
                target.secret_ref =
                    format!("vault://secret/config/example/storage_events/targets/t{i}/hmac#value");
                target
            })
            .collect();
        let err = config.validate().expect_err("too many targets");
        assert!(err.to_string().contains("at most 16"), "{err}");

        let mut config = valid_config();
        config.storage_events.max_in_flight = 0;
        let err = config.validate().expect_err("max_in_flight");
        assert!(err.to_string().contains("max_in_flight"), "{err}");
    }

    /// WH-11: SecretRef shape + per-target namespace are enforced in both
    /// enabled and disabled modes (string-level only, no vault resolution),
    /// and diagnostics/Debug never carry the ref URI or secret material.
    #[test]
    fn storage_events_secret_redaction() {
        const VALID_REF: &str =
            "vault://secret/config/example/storage_events/targets/ops-main/hmac#value";
        let secret_material = "hex:deadbeef";

        // The canonical namespace passes in both modes.
        let mut disabled = valid_config();
        disabled.storage_events.targets = vec![sample_target()];
        disabled
            .validate()
            .expect("disabled mode accepts the canonical namespace");
        let mut enabled = storage_only_none();
        enabled.storage_events.enabled = true;
        enabled.storage_events.installation_id = Some("prod-primary-01".to_string());
        enabled.storage_events.targets = vec![sample_target()];
        enabled
            .validate()
            .expect("enabled mode accepts the canonical namespace");

        let parsed = SecretRef::parse(VALID_REF).expect("canonical ref parses");
        assert_eq!(
            format!("{parsed:?}"),
            "SecretRef(\"vault://secret/***#***\")"
        );
        assert_eq!(parsed.to_string(), "vault://secret/***#***");

        for (label, bad_ref) in [
            (
                "wrong prefix",
                "vault://secret/prod/storage_events/targets/ops-main/hmac#value",
            ),
            (
                "wrong path segment",
                "vault://secret/config/example/storage_events/targets/other/hmac#value",
            ),
            (
                "extra profile segments",
                "vault://secret/config/a/b/storage_events/targets/ops-main/hmac#value",
            ),
            (
                "missing #field",
                "vault://secret/config/example/storage_events/targets/ops-main/hmac",
            ),
        ] {
            for (mode_label, mut config) in [
                ("disabled", valid_config()),
                ("enabled", {
                    let mut config = storage_only_none();
                    config.storage_events.enabled = true;
                    config.storage_events.installation_id = Some("prod-primary-01".to_string());
                    config
                }),
            ] {
                let mut target = sample_target();
                target.secret_ref = bad_ref.to_string();
                config.storage_events.targets = vec![target];
                let err = config
                    .validate()
                    .expect_err(&format!("{mode_label} mode must reject {label}"));
                let message = err.to_string();
                assert!(
                    message.contains("secret_ref"),
                    "{mode_label}/{label} must name the field: {message}"
                );
                assert!(
                    !message.contains(bad_ref),
                    "{mode_label}/{label} leaked the SecretRef URI: {message}"
                );
                assert!(
                    !message.contains(secret_material),
                    "{mode_label}/{label} leaked secret material: {message}"
                );
            }
        }
    }

    const GITHUB_SYNC_KEY_REF: &str = "vault://secret/config/example/github_sync/ssh_key#value";
    const GITHUB_SYNC_KEY_REF_MARKER: &str = "gs04-redact-token";

    fn github_sync_enabled_base() -> Config {
        let mut config = storage_only_none();
        config.github_sync.enabled = true;
        config.github_sync.ssh_host_key = "ssh-ed25519 AAAA".to_string();
        config.github_sync.ssh_key_ref = GITHUB_SYNC_KEY_REF.to_string();
        config.github_sync.bindings = vec![GithubSyncBinding {
            id: "core".to_string(),
            path: "/project/core".to_string(),
            remote: "example/core".to_string(),
        }];
        config
    }

    fn distinctive_github_sync_ref() -> String {
        format!("vault://secret/config/example/github_sync/ssh_key#{GITHUB_SYNC_KEY_REF_MARKER}")
    }

    #[test]
    fn github_sync_global_gates() {
        // validate() reads process env. Hold the same lock as the legacy-mail
        // test, which temporarily sets MEGA_MAIL__ENABLED.
        let _env = crate::config::testing::env_lock();
        github_sync_enabled_base()
            .validate()
            .expect("storage-only sha1 plus host key, namespaced ref, and one binding");

        let mut no_auth = valid_config();
        no_auth.github_sync.enabled = true;
        no_auth.github_sync.ssh_host_key = "ssh-ed25519 AAAA".to_string();
        no_auth.github_sync.ssh_key_ref = GITHUB_SYNC_KEY_REF.to_string();
        no_auth.github_sync.bindings = vec![GithubSyncBinding {
            id: "core".to_string(),
            path: "/project/core".to_string(),
            remote: "example/core".to_string(),
        }];
        let err = no_auth
            .validate()
            .expect_err("enabled=true requires git.push_auth");
        assert!(err.to_string().contains("git.push_auth"), "{err}");
        assert!(err.to_string().contains("[github_sync]"), "{err}");

        let mut empty_bindings = github_sync_enabled_base();
        empty_bindings.github_sync.bindings.clear();
        let err = empty_bindings
            .validate()
            .expect_err("enabled=true requires bindings");
        assert!(err.to_string().contains("bindings"), "{err}");

        let mut bad_hash = github_sync_enabled_base();
        bad_hash.monorepo.object_format = MonoObjectFormat::Sha256;
        let err = bad_hash.validate().expect_err("enabled=true requires sha1");
        assert!(err.to_string().contains("object_format"), "{err}");
        assert!(err.to_string().contains("sha1"), "{err}");

        let mut empty_host_key = github_sync_enabled_base();
        empty_host_key.github_sync.ssh_host_key.clear();
        let err = empty_host_key
            .validate()
            .expect_err("enabled=true requires ssh_host_key");
        assert!(err.to_string().contains("ssh_host_key"), "{err}");

        let mut empty_ref = github_sync_enabled_base();
        empty_ref.github_sync.ssh_key_ref.clear();
        let err = empty_ref
            .validate()
            .expect_err("enabled=true requires ssh_key_ref");
        assert!(err.to_string().contains("ssh_key_ref"), "{err}");

        let mut bad_ns = github_sync_enabled_base();
        bad_ns.github_sync.ssh_key_ref =
            "vault://secret/config/example/other/ssh_key#value".to_string();
        let err = bad_ns
            .validate()
            .expect_err("enabled=true rejects the wrong SecretRef namespace");
        assert!(err.to_string().contains("github_sync.ssh_key_ref"), "{err}");
    }

    struct CountingResolver {
        calls: AtomicUsize,
    }

    #[async_trait]
    impl SecretResolver for CountingResolver {
        async fn resolve(&self, _: &SecretRef) -> Result<String, MegaError> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(MegaError::Other(
                "github_sync validate must not resolve vault".to_string(),
            ))
        }

        async fn evict(&self, _: &SecretRef) {}

        async fn evict_all(&self) {}
    }

    #[test]
    fn github_sync_disabled_validation_layers() {
        let _env = crate::config::testing::env_lock();
        let resolver = CountingResolver {
            calls: AtomicUsize::new(0),
        };
        let mut disabled = valid_config();
        disabled.github_sync.ssh_key_ref = GITHUB_SYNC_KEY_REF.to_string();
        super::validate_github_sync_config_inner(&disabled, Some(&resolver))
            .expect("disabled mode still accepts a namespaced ssh_key_ref");
        assert_eq!(
            resolver.calls.load(Ordering::SeqCst),
            0,
            "disabled validate must not resolve vault"
        );
        disabled
            .validate()
            .expect("public validate path also skips vault");

        let mut missing_field = valid_config();
        missing_field.github_sync.ssh_key_ref =
            "vault://secret/config/example/github_sync/ssh_key".to_string();
        let err = missing_field
            .validate()
            .expect_err("disabled mode still parses ssh_key_ref");
        assert!(err.to_string().contains("github_sync.ssh_key_ref"), "{err}");
        assert!(err.to_string().contains("#field"), "{err}");

        let mut wrong_ns = valid_config();
        wrong_ns.github_sync.ssh_key_ref =
            "vault://secret/config/example/other/ssh_key#value".to_string();
        let err = wrong_ns
            .validate()
            .expect_err("disabled mode still checks the namespace");
        assert!(err.to_string().contains("github_sync.ssh_key_ref"), "{err}");
    }

    #[test]
    fn github_sync_errors_redact_secret_ref() {
        let _env = crate::config::testing::env_lock();
        let leaked = distinctive_github_sync_ref();
        let cases: Vec<(&str, Config)> = vec![
            ("disabled-parse", {
                let mut config = valid_config();
                config.github_sync.ssh_key_ref = format!(
                    "vault://secret/config/example/github_sync/ssh_key{GITHUB_SYNC_KEY_REF_MARKER}"
                );
                config
            }),
            ("disabled-namespace", {
                let mut config = valid_config();
                config.github_sync.ssh_key_ref = format!(
                    "vault://secret/config/example/other/ssh_key#{GITHUB_SYNC_KEY_REF_MARKER}"
                );
                config
            }),
            ("enabled-push-auth", {
                let mut config = valid_config();
                config.github_sync.enabled = true;
                config.github_sync.ssh_host_key = "ssh-ed25519 AAAA".to_string();
                config.github_sync.ssh_key_ref = leaked.clone();
                config.github_sync.bindings = vec![GithubSyncBinding {
                    id: "core".to_string(),
                    path: "/project/core".to_string(),
                    remote: "example/core".to_string(),
                }];
                config
            }),
            ("enabled-bindings", {
                let mut config = github_sync_enabled_base();
                config.github_sync.ssh_key_ref = leaked.clone();
                config.github_sync.bindings.clear();
                config
            }),
            ("enabled-object-format", {
                let mut config = github_sync_enabled_base();
                config.github_sync.ssh_key_ref = leaked.clone();
                config.monorepo.object_format = MonoObjectFormat::Sha256;
                config
            }),
            ("enabled-host-key", {
                let mut config = github_sync_enabled_base();
                config.github_sync.ssh_key_ref = leaked.clone();
                config.github_sync.ssh_host_key.clear();
                config
            }),
            ("enabled-namespace", {
                let mut config = github_sync_enabled_base();
                config.github_sync.ssh_key_ref = leaked
                    .clone()
                    .replace("github_sync/ssh_key", "other/ssh_key");
                config
            }),
        ];

        for (label, config) in cases {
            let err = config
                .validate()
                .expect_err(&format!("{label} must fail closed"));
            let message = err.to_string();
            assert!(
                !message.contains(&leaked),
                "{label} leaked ssh_key_ref: {message}"
            );
            assert!(
                !message.contains(GITHUB_SYNC_KEY_REF_MARKER),
                "{label} leaked the secret-ref marker: {message}"
            );
        }
    }

    fn github_sync_binding(id: &str, path: &str, remote: &str) -> GithubSyncBinding {
        GithubSyncBinding {
            id: id.to_string(),
            path: path.to_string(),
            remote: remote.to_string(),
        }
    }

    #[test]
    fn github_sync_binding_identity() {
        let _env = crate::config::testing::env_lock();
        github_sync_enabled_base()
            .validate()
            .expect("the GS-04 happy path binding remains valid");

        let mut empty_id = github_sync_enabled_base();
        empty_id.github_sync.bindings[0].id.clear();
        let err = empty_id.validate().expect_err("empty id");
        assert!(err.to_string().contains("bindings[1].id"), "{err}");
        assert!(err.to_string().contains("1..32"), "{err}");

        let mut too_long = github_sync_enabled_base();
        too_long.github_sync.bindings[0].id = "a".repeat(33);
        let err = too_long.validate().expect_err("id longer than 32");
        assert!(err.to_string().contains("bindings[1].id"), "{err}");

        let mut dotted = github_sync_enabled_base();
        dotted.github_sync.bindings[0].id = "core.id".to_string();
        let err = dotted.validate().expect_err("id rejects '.'");
        assert!(err.to_string().contains("bindings[1].id"), "{err}");

        let mut duplicate = github_sync_enabled_base();
        duplicate.github_sync.bindings = vec![
            github_sync_binding("core", "/project/core", "example/core"),
            github_sync_binding("core", "/project/other", "example/other"),
        ];
        let err = duplicate.validate().expect_err("duplicate id");
        let message = err.to_string();
        assert!(message.contains("bindings[1].id"), "{err}");
        assert!(message.contains("bindings[2].id"), "{err}");
        assert!(message.contains("not unique"), "{err}");
    }

    #[test]
    fn github_sync_binding_path() {
        let _env = crate::config::testing::env_lock();
        let mut relative = github_sync_enabled_base();
        relative.github_sync.bindings[0].path = "project/core".to_string();
        let err = relative.validate().expect_err("relative path");
        assert!(err.to_string().contains("canonical absolute path"), "{err}");

        for invalid in [
            "/project/./core",
            "/project/../core",
            "/project//core",
            "/project/core/",
        ] {
            let mut config = github_sync_enabled_base();
            config.github_sync.bindings[0].path = invalid.to_string();
            let err = config
                .validate()
                .expect_err(&format!("{invalid} must be rejected"));
            assert!(
                err.to_string().contains("canonical absolute path"),
                "{invalid}: {err}"
            );
        }

        let mut sibling = github_sync_enabled_base();
        sibling.github_sync.bindings[0].path = "/projectX/core".to_string();
        let err = sibling
            .validate()
            .expect_err("/projectX is not under /project");
        assert!(err.to_string().contains("under /project"), "{err}");
        assert!(err.to_string().contains("component boundary"), "{err}");

        let mut root_only = github_sync_enabled_base();
        root_only.github_sync.bindings[0].path = "/project".to_string();
        let err = root_only
            .validate()
            .expect_err("/project itself is not under /project");
        assert!(err.to_string().contains("under /project"), "{err}");

        let mut imported = github_sync_enabled_base();
        imported.monorepo.import_dir = PathBuf::from("/project/vendor");
        imported.github_sync.bindings[0].path = "/project/vendor/lib".to_string();
        let err = imported.validate().expect_err("path under import_dir");
        assert!(
            err.to_string()
                .contains("path must not be under monorepo.import_dir"),
            "{err}"
        );

        // A noncanonical import_dir no longer reaches the binding check: the
        // monorepo shape check rejects it first (plan-20260923 FU-04).
        let mut dotted_import = github_sync_enabled_base();
        dotted_import.monorepo.import_dir = PathBuf::from("/project/./vendor");
        dotted_import.github_sync.bindings[0].path = "/project/vendor/lib".to_string();
        let err = dotted_import
            .validate()
            .expect_err("noncanonical import_dir is rejected");
        assert!(
            err.to_string()
                .contains("monorepo.import_dir must be a canonical absolute non-root path"),
            "{err}"
        );

        let mut duplicate = github_sync_enabled_base();
        duplicate.github_sync.bindings = vec![
            github_sync_binding("core", "/project/core", "example/core"),
            github_sync_binding("other", "/project/core", "example/other"),
        ];
        let err = duplicate.validate().expect_err("duplicate path");
        let message = err.to_string();
        assert!(message.contains("bindings[1].path"), "{err}");
        assert!(message.contains("bindings[2].path"), "{err}");
    }

    #[test]
    fn github_sync_binding_remote() {
        let _env = crate::config::testing::env_lock();
        for invalid in [
            "../repo",
            "./repo",
            "owner/..",
            "owner/.",
            "owner/re po",
            "owner/re;po",
            "owner/$()",
        ] {
            let mut config = github_sync_enabled_base();
            config.github_sync.bindings[0].remote = invalid.to_string();
            let err = config
                .validate()
                .expect_err(&format!("{invalid} must be rejected"));
            assert!(
                err.to_string().contains("bindings[1].remote"),
                "{invalid}: {err}"
            );
            assert!(
                err.to_string().contains("<owner>/<repo>"),
                "{invalid}: {err}"
            );
        }

        let mut duplicate = github_sync_enabled_base();
        duplicate.github_sync.bindings = vec![
            github_sync_binding("core", "/project/core", "example/core"),
            github_sync_binding("other", "/project/other", "example/core"),
        ];
        let err = duplicate.validate().expect_err("duplicate remote");
        let message = err.to_string();
        assert!(message.contains("bindings[1].remote"), "{err}");
        assert!(message.contains("bindings[2].remote"), "{err}");
    }

    #[test]
    fn bot_auth_config_defaults_fail_closed_constraints_and_rotation_rules() {
        let config = valid_config();
        assert!(!config.bot_auth.enabled);
        assert_eq!(config.bot_auth.issuer, "megaui");
        assert_eq!(config.bot_auth.audience, "mega2");
        assert_eq!(config.bot_auth.kid, None);
        assert_eq!(config.bot_auth.hmac_secret, None);
        assert_eq!(config.bot_auth.previous_kid, None);
        assert_eq!(config.bot_auth.previous_hmac_secret, None);
        assert_eq!(config.bot_auth.max_skew_secs, 10);
        assert_eq!(crate::config::BOT_ASSERTION_MAX_TTL_SECS, 60);
        config
            .validate()
            .expect("default disabled bot_auth must validate");

        // Known fields whitelist and sensitive paths.
        assert!(known_fields("").unwrap().contains(&"bot_auth"));
        assert_eq!(
            known_fields("bot_auth").unwrap(),
            &[
                "enabled",
                "issuer",
                "audience",
                "kid",
                "hmac_secret",
                "previous_kid",
                "previous_hmac_secret",
                "max_skew_secs",
            ]
        );
        assert!(is_sensitive_source_field_path("bot_auth.hmac_secret"));
        assert!(is_sensitive_source_field_path(
            "bot_auth.previous_hmac_secret"
        ));

        // Unknown key rejected.
        let unknown: toml::Value = toml::from_str(
            r#"
            [bot_auth]
            enabled = false
            max_ttl_secs = 30
            "#,
        )
        .expect("parse unknown bot_auth key");
        let err = reject_unknown_fields(&unknown).expect_err("unknown bot_auth key must fail");
        assert!(err.to_string().contains("bot_auth.max_ttl_secs"), "{err}");

        // Valid enabled configuration (review + cedar enforce + kid + >=32B secret + skew <= 30).
        let valid_secret = "bot-auth-primary-hmac-secret-0123456789abcdef";
        let prev_secret = "bot-auth-previous-hmac-secret-fedcba9876543210";
        let enabled_base = || {
            let mut cfg = valid_config();
            cfg.monorepo.push_policy = PushPolicy::Review;
            cfg.cedar.enforcement = "enforce".to_string();
            cfg.bot_auth.enabled = true;
            cfg.bot_auth.kid = Some("k-active".to_string());
            cfg.bot_auth.hmac_secret = Some(crate::config::secret::SecretString::new(valid_secret));
            cfg
        };
        enabled_base()
            .validate()
            .expect("valid enabled bot_auth config must pass");

        // Trunk mode rejected when enabled.
        let mut trunk_cfg = enabled_base();
        trunk_cfg.monorepo.push_policy = PushPolicy::Trunk;
        trunk_cfg.git.push_auth = Some(PushAuth::None);
        trunk_cfg.git.ssh_receive_pack = Some(false);
        trunk_cfg.cedar.enforcement = "off".to_string();
        let err = trunk_cfg
            .validate()
            .expect_err("bot_auth enabled in trunk mode must fail");
        assert!(
            err.to_string().contains("monorepo.push_policy")
                || err.to_string().contains("cedar.enforcement"),
            "{err}"
        );

        // Cedar enforcement off and shadow rejected when enabled.
        for bad_enforcement in ["off", "shadow"] {
            let mut cfg = enabled_base();
            cfg.cedar.enforcement = bad_enforcement.to_string();
            let err = cfg
                .validate()
                .expect_err("bot_auth enabled without cedar enforce must fail");
            assert!(err.to_string().contains("cedar.enforcement"), "{err}");
        }

        // Missing or blank kid rejected when enabled.
        for bad_kid in [None, Some(String::new()), Some("   ".to_string())] {
            let mut cfg = enabled_base();
            cfg.bot_auth.kid = bad_kid;
            let err = cfg
                .validate()
                .expect_err("bot_auth enabled with missing/blank kid must fail");
            assert!(err.to_string().contains("bot_auth.kid"), "{err}");
        }

        // Missing or short hmac_secret rejected without leaking plaintext.
        let short_secret = "short-bot-secret-value-leakcheck";
        assert!(short_secret.len() >= 32);
        let too_short = "short-secret-leakcheck-1234567";
        assert_eq!(too_short.len(), 30);
        for bad_secret in [
            None,
            Some(crate::config::secret::SecretString::new("   ")),
            Some(crate::config::secret::SecretString::new(too_short)),
        ] {
            let mut cfg = enabled_base();
            cfg.bot_auth.hmac_secret = bad_secret;
            let err = cfg
                .validate()
                .expect_err("missing/short bot_auth.hmac_secret must fail");
            let msg = err.to_string();
            assert!(msg.contains("bot_auth.hmac_secret"), "{msg}");
            assert!(!msg.contains(too_short), "error leaked secret: {msg}");
        }

        // max_skew_secs bounds: 0 and 30 valid, 31 rejected.
        for ok_skew in [0, 10, 30] {
            let mut cfg = enabled_base();
            cfg.bot_auth.max_skew_secs = ok_skew;
            cfg.validate()
                .unwrap_or_else(|e| panic!("max_skew_secs={ok_skew} must pass: {e}"));
        }
        let mut bad_skew = enabled_base();
        bad_skew.bot_auth.max_skew_secs = 31;
        let err = bad_skew
            .validate()
            .expect_err("max_skew_secs > 30 must fail");
        assert!(err.to_string().contains("bot_auth.max_skew_secs"), "{err}");

        // 2-slot key rotation: must be paired, non-empty, >=32B, and previous_kid != kid.
        let mut only_prev_kid = enabled_base();
        only_prev_kid.bot_auth.previous_kid = Some("k-prev".to_string());
        let err = only_prev_kid
            .validate()
            .expect_err("previous_kid without previous_hmac_secret must fail");
        assert!(err.to_string().contains("previous_kid"), "{err}");

        let mut only_prev_secret = enabled_base();
        only_prev_secret.bot_auth.previous_hmac_secret =
            Some(crate::config::secret::SecretString::new(prev_secret));
        let err = only_prev_secret
            .validate()
            .expect_err("previous_hmac_secret without previous_kid must fail");
        assert!(err.to_string().contains("previous_hmac_secret"), "{err}");

        let mut short_prev_secret = enabled_base();
        short_prev_secret.bot_auth.previous_kid = Some("k-prev".to_string());
        short_prev_secret.bot_auth.previous_hmac_secret =
            Some(crate::config::secret::SecretString::new(too_short));
        let err = short_prev_secret
            .validate()
            .expect_err("short previous_hmac_secret must fail");
        let msg = err.to_string();
        assert!(msg.contains("bot_auth.previous_hmac_secret"), "{msg}");
        assert!(!msg.contains(too_short), "error leaked prev secret: {msg}");

        let mut dup_kid = enabled_base();
        dup_kid.bot_auth.previous_kid = Some("k-active".to_string());
        dup_kid.bot_auth.previous_hmac_secret =
            Some(crate::config::secret::SecretString::new(prev_secret));
        let err = dup_kid
            .validate()
            .expect_err("previous_kid == kid must fail");
        assert!(err.to_string().contains("previous_kid"), "{err}");

        let mut valid_rotation = enabled_base();
        valid_rotation.bot_auth.previous_kid = Some("k-prev".to_string());
        valid_rotation.bot_auth.previous_hmac_secret =
            Some(crate::config::secret::SecretString::new(prev_secret));
        valid_rotation
            .validate()
            .expect("valid 2-slot rotation must pass");
    }

    #[test]
    fn mst2_writer_epoch_validation_and_known_field() {
        let temp = tempfile::tempdir().unwrap();
        let mut cfg = crate::config::testing::isolated_config(temp.path().join("cfg"));
        assert_eq!(cfg.mst2.writer_epoch, 1);
        cfg.validate()
            .expect("default writer_epoch = 1 must validate");

        cfg.mst2.writer_epoch = 0;
        let err = cfg.validate().expect_err("writer_epoch = 0 must fail");
        assert!(err.to_string().contains("mst2.writer_epoch"), "{err}");

        cfg.mst2.writer_epoch = (i64::MAX as u64) + 1;
        let err = cfg
            .validate()
            .expect_err("writer_epoch > i64::MAX must fail");
        assert!(err.to_string().contains("mst2.writer_epoch"), "{err}");

        assert!(
            is_known_field_path("mst2.writer_epoch"),
            "mst2.writer_epoch must be registered in known_fields"
        );
    }
}
