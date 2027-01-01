use std::path::PathBuf;

use git_internal::hash::HashKind;
use serde::{Deserialize, Deserializer, Serialize};

use super::{ObjectStorageConfig, mega_base, mega_cache, secret};
use crate::common::errors::MegaError;

#[derive(Deserialize, Debug, Clone)]
pub struct Config {
    pub base_dir: PathBuf,
    pub log: LogConfig,
    pub database: DbConfig,
    pub monorepo: MonoConfig,
    pub pack: PackConfig,
    pub lfs: LFSConfig,
    #[serde(default)]
    pub blame: BlameConfig,
    /// MST/2 snapshot surface (specs Mega_ScorpioFS_MST2 00/03/04). Every
    /// capability stays off unless explicitly enabled; resolver endpoints are
    /// registered only when `mst2.enabled` is true.
    #[serde(default)]
    pub mst2: Mst2Config,
    pub redis: RedisConfig,
    #[serde(default)]
    pub buck: Option<BuckConfig>,
    pub object_storage: ObjectStorageConfig,
    /// Repository artifact storage HTTP protocol.
    #[serde(default)]
    pub artifacts: ArtifactsConfig,
    /// Background GC for `artifact_objects` rows with no `artifact_set_files` references
    /// (`docs/artifacts-protocol.md` §10.6).
    #[serde(default)]
    pub artifacts_gc: ArtifactGcConfig,
    /// View projection configuration. The P0 surface remains disabled until an
    /// operator explicitly enables it on a trunk, sha1 deployment.
    #[serde(default)]
    pub views: ViewsConfig,
    /// Global notification subsystem settings (kill switch, defaults). Per-user
    /// preferences still live in the DB; this is the global layer
    /// (docs/notification.md phase 5).
    #[serde(default)]
    pub notification: Option<NotificationConfig>,
    /// Vault runtime settings (e.g. secret-access audit). Bootstrap material
    /// (unseal shares / runtime tokens) lives in the `core_key.json` key file,
    /// not here (docs/vault.md stage H).
    #[serde(default)]
    pub vault: Option<VaultConfig>,
    /// OAuth / browser-facing HTTP settings (currently the CORS allow-list).
    #[serde(default)]
    pub oauth: Option<OAuthConfig>,
    /// Git protocol settings (docs/refactoring/protocol.md Stage 4).
    #[serde(default)]
    pub git: GitConfig,
    /// OCI Distribution (container registry) settings, plan-20260902.
    /// `enabled = true` requires storage-only (`git.push_auth` set); the
    /// `/v2` protocol surface is only mounted under that combination.
    #[serde(default)]
    pub oci: OciConfig,
    /// Storage-only committed-write outbound emitter, plan-20260912.
    /// `enabled = true` requires storage-only (`git.push_auth` set). Default
    /// disabled; all fields are restart-required. This card is the config
    /// surface only — no delivery until later WH cards bind a runtime.
    #[serde(default)]
    pub storage_events: StorageEventsConfig,
    /// GitHub outbound sync schema (plan-20260916 GS-03). Default disabled;
    /// this card is structure only — no semantic checks and no runtime.
    #[serde(default)]
    pub github_sync: GithubSyncConfig,
    /// Authorization enforcement switch (`[cedar]`), ADR-UN-01. Default `off`
    /// (no build, no consume of authorization data).
    #[serde(default)]
    pub cedar: CedarConfig,
    /// Traces archive enablement and deployment identity (MTR-50). Default
    /// off. `server_id` is an operator UUID, never generated at startup,
    /// reload, or service reinitialization. Protocol budgets are not fields
    /// of this section.
    #[serde(default)]
    pub traces: TracesConfig,
    /// External CI check callback verification and merge gate (`[ci_checks]`, `CLB-11`).
    /// Default disabled (`enabled = false`) for safe backward compatibility.
    #[serde(default)]
    pub ci_checks: CiChecksConfig,
    /// Outbound CL webhook delivery policy and outbox bounds (`[webhook_delivery]`, `CLB-12`).
    /// Defaults to strict public HTTPS delivery with bounded deadlines and lease fencing.
    #[serde(default)]
    pub webhook_delivery: WebhookDeliveryConfig,
    /// Delegated service-principal bot assertion verification (`[bot_auth]`, `SPB-01`).
    /// Default disabled (`enabled = false`) for safe backward compatibility.
    #[serde(default)]
    pub bot_auth: BotAuthConfig,
}

pub const WEBHOOK_DELIVERY_MIN_TOTAL_DEADLINE_SECS: u64 = 5;
pub const WEBHOOK_DELIVERY_MAX_TOTAL_DEADLINE_SECS: u64 = 60;
pub const WEBHOOK_DELIVERY_DEFAULT_TOTAL_DEADLINE_SECS: u64 = 60;
pub const WEBHOOK_DELIVERY_LEASE_MARGIN_SECS: u64 = 30;
pub const WEBHOOK_DELIVERY_DEFAULT_OUTBOX_LEASE_SECS: u64 = 90;
pub const WEBHOOK_DELIVERY_MIN_MAX_IN_FLIGHT: usize = 1;
pub const WEBHOOK_DELIVERY_MAX_MAX_IN_FLIGHT: usize = 16;
pub const WEBHOOK_DELIVERY_DEFAULT_MAX_IN_FLIGHT: usize = 4;
pub const WEBHOOK_DELIVERY_MIN_REDRIVE_AGE_SECS: u64 = 3_600;
pub const WEBHOOK_DELIVERY_MAX_REDRIVE_AGE_SECS: u64 = 604_800;
pub const WEBHOOK_DELIVERY_DEFAULT_REDRIVE_AGE_SECS: u64 = 604_800;

/// `[webhook_delivery]` outbound delivery policy and transactional outbox limits.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct WebhookDeliveryConfig {
    #[serde(default)]
    pub allow_http: bool,
    #[serde(default)]
    pub allow_loopback: bool,
    #[serde(default)]
    pub allowed_private_cidrs: Vec<String>,
    #[serde(default = "default_webhook_total_deadline_secs")]
    pub total_deadline_secs: u64,
    #[serde(default = "default_webhook_outbox_lease_secs")]
    pub outbox_lease_secs: u64,
    #[serde(default = "default_webhook_max_in_flight")]
    pub max_in_flight: usize,
    #[serde(default = "default_webhook_max_redrive_age_secs")]
    pub max_redrive_age_secs: u64,
}

fn default_webhook_total_deadline_secs() -> u64 {
    WEBHOOK_DELIVERY_DEFAULT_TOTAL_DEADLINE_SECS
}

fn default_webhook_outbox_lease_secs() -> u64 {
    WEBHOOK_DELIVERY_DEFAULT_OUTBOX_LEASE_SECS
}

fn default_webhook_max_in_flight() -> usize {
    WEBHOOK_DELIVERY_DEFAULT_MAX_IN_FLIGHT
}

fn default_webhook_max_redrive_age_secs() -> u64 {
    WEBHOOK_DELIVERY_DEFAULT_REDRIVE_AGE_SECS
}

impl Default for WebhookDeliveryConfig {
    fn default() -> Self {
        Self {
            allow_http: false,
            allow_loopback: false,
            allowed_private_cidrs: Vec::new(),
            total_deadline_secs: WEBHOOK_DELIVERY_DEFAULT_TOTAL_DEADLINE_SECS,
            outbox_lease_secs: WEBHOOK_DELIVERY_DEFAULT_OUTBOX_LEASE_SECS,
            max_in_flight: WEBHOOK_DELIVERY_DEFAULT_MAX_IN_FLIGHT,
            max_redrive_age_secs: WEBHOOK_DELIVERY_DEFAULT_REDRIVE_AGE_SECS,
        }
    }
}

/// Parsed IPv4/IPv6 CIDR block shared by startup validation (`CLB-12`) and runtime
/// webhook IP-pinning (`CLB-18`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ParsedCidr {
    V4 { network: u32, prefix_len: u8 },
    V6 { network: u128, prefix_len: u8 },
}

impl ParsedCidr {
    pub fn parse(raw: &str) -> Result<Self, MegaError> {
        let trimmed = raw.trim();
        let Some((ip_part, prefix_part)) = trimmed.split_once('/') else {
            return Err(MegaError::Other(format!(
                "invalid CIDR '{raw}': expected <ip>/<prefix>"
            )));
        };
        if prefix_part.contains('/') {
            return Err(MegaError::Other(format!(
                "invalid CIDR '{raw}': unexpected extra '/'"
            )));
        }
        let ip: std::net::IpAddr = ip_part
            .parse()
            .map_err(|_| MegaError::Other(format!("invalid IP address in CIDR '{raw}'")))?;
        let prefix_len: u8 = prefix_part
            .parse()
            .map_err(|_| MegaError::Other(format!("invalid prefix length in CIDR '{raw}'")))?;
        match ip {
            std::net::IpAddr::V4(v4) => {
                if prefix_len > 32 {
                    return Err(MegaError::Other(format!(
                        "invalid IPv4 CIDR prefix length in '{raw}': must be <= 32"
                    )));
                }
                let mask = ipv4_prefix_mask(prefix_len);
                Ok(Self::V4 {
                    network: u32::from(v4) & mask,
                    prefix_len,
                })
            }
            std::net::IpAddr::V6(v6) => {
                if prefix_len > 128 {
                    return Err(MegaError::Other(format!(
                        "invalid IPv6 CIDR prefix length in '{raw}': must be <= 128"
                    )));
                }
                let mask = ipv6_prefix_mask(prefix_len);
                Ok(Self::V6 {
                    network: u128::from(v6) & mask,
                    prefix_len,
                })
            }
        }
    }

    pub fn is_wildcard(self) -> bool {
        match self {
            Self::V4 { prefix_len, .. } | Self::V6 { prefix_len, .. } => prefix_len == 0,
        }
    }

    /// Returns `true` if this CIDR overlaps `169.254.0.0/16` (or IPv4-mapped
    /// `::ffff:169.254.0.0/112`).
    pub fn overlaps_link_local_metadata(self) -> bool {
        const METADATA_V4_NET: u32 = u32::from_be_bytes([169, 254, 0, 0]);
        const METADATA_V4_PREFIX: u8 = 16;
        const METADATA_V4_MAPPED_V6_NET: u128 = 0x0000_0000_0000_0000_0000_ffff_a9fe_0000;
        const METADATA_V4_MAPPED_V6_PREFIX: u8 = 112;

        match self {
            Self::V4 {
                network,
                prefix_len,
            } => {
                let common = prefix_len.min(METADATA_V4_PREFIX);
                let mask = ipv4_prefix_mask(common);
                (network & mask) == (METADATA_V4_NET & mask)
            }
            Self::V6 {
                network,
                prefix_len,
            } => {
                let common = prefix_len.min(METADATA_V4_MAPPED_V6_PREFIX);
                let mask = ipv6_prefix_mask(common);
                (network & mask) == (METADATA_V4_MAPPED_V6_NET & mask)
            }
        }
    }

    pub fn contains(self, ip: std::net::IpAddr) -> bool {
        match (self, ip) {
            (
                Self::V4 {
                    network,
                    prefix_len,
                },
                std::net::IpAddr::V4(v4),
            ) => (u32::from(v4) & ipv4_prefix_mask(prefix_len)) == network,
            (
                Self::V6 {
                    network,
                    prefix_len,
                },
                std::net::IpAddr::V6(v6),
            ) => (u128::from(v6) & ipv6_prefix_mask(prefix_len)) == network,
            _ => false,
        }
    }
}

fn ipv4_prefix_mask(prefix_len: u8) -> u32 {
    if prefix_len == 0 {
        0
    } else {
        u32::MAX << (32 - prefix_len)
    }
}

fn ipv6_prefix_mask(prefix_len: u8) -> u128 {
    if prefix_len == 0 {
        0
    } else {
        u128::MAX << (128 - prefix_len)
    }
}

pub const CI_CHECKS_MIN_HMAC_SECRET_BYTES: usize = 32;
pub const CI_CHECKS_DEFAULT_MAX_SKEW_SECS: u64 = 300;
pub const CI_CHECKS_DEFAULT_NONCE_RETENTION_SECS: u64 = 604_800;
pub const CI_CHECKS_MIN_NONCE_RETENTION_SECS: u64 = 604_800;

/// `[ci_checks]` external CI callback verification and merge-gate configuration.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct CiChecksConfig {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub hmac_secret: Option<secret::SecretString>,
    #[serde(default = "default_ci_checks_max_skew_secs")]
    pub max_skew_secs: u64,
    #[serde(default = "default_ci_checks_nonce_retention_secs")]
    pub nonce_retention_secs: u64,
}

fn default_ci_checks_max_skew_secs() -> u64 {
    CI_CHECKS_DEFAULT_MAX_SKEW_SECS
}

fn default_ci_checks_nonce_retention_secs() -> u64 {
    CI_CHECKS_DEFAULT_NONCE_RETENTION_SECS
}

impl Default for CiChecksConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            hmac_secret: None,
            max_skew_secs: CI_CHECKS_DEFAULT_MAX_SKEW_SECS,
            nonce_retention_secs: CI_CHECKS_DEFAULT_NONCE_RETENTION_SECS,
        }
    }
}

/// Fixed protocol upper bound on delegated bot assertion TTL (`exp - iat <= 60`).
/// Intentionally a compile-time constant so operator misconfiguration cannot break
/// `megaui`'s fixed 60-second issuance contract (`ADR-SPB-01`).
pub const BOT_ASSERTION_MAX_TTL_SECS: u64 = 60;
pub const BOT_AUTH_MIN_HMAC_SECRET_BYTES: usize = 32;
pub const BOT_AUTH_DEFAULT_MAX_SKEW_SECS: u64 = 10;
pub const BOT_AUTH_MAX_SKEW_SECS: u64 = 30;
pub const BOT_AUTH_DEFAULT_ISSUER: &str = "megaui";
pub const BOT_AUTH_DEFAULT_AUDIENCE: &str = "mega2";

/// `[bot_auth]` delegated service-principal bot HS256 assertion verification settings.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct BotAuthConfig {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default = "default_bot_auth_issuer")]
    pub issuer: String,
    #[serde(default = "default_bot_auth_audience")]
    pub audience: String,
    #[serde(default)]
    pub kid: Option<String>,
    #[serde(default)]
    pub hmac_secret: Option<secret::SecretString>,
    #[serde(default)]
    pub previous_kid: Option<String>,
    #[serde(default)]
    pub previous_hmac_secret: Option<secret::SecretString>,
    #[serde(default = "default_bot_auth_max_skew_secs")]
    pub max_skew_secs: u64,
}

fn default_bot_auth_issuer() -> String {
    BOT_AUTH_DEFAULT_ISSUER.to_string()
}

fn default_bot_auth_audience() -> String {
    BOT_AUTH_DEFAULT_AUDIENCE.to_string()
}

fn default_bot_auth_max_skew_secs() -> u64 {
    BOT_AUTH_DEFAULT_MAX_SKEW_SECS
}

impl Default for BotAuthConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            issuer: default_bot_auth_issuer(),
            audience: default_bot_auth_audience(),
            kid: None,
            hmac_secret: None,
            previous_kid: None,
            previous_hmac_secret: None,
            max_skew_secs: BOT_AUTH_DEFAULT_MAX_SKEW_SECS,
        }
    }
}

fn default_traces_public_read() -> bool {
    true
}

/// `[traces]` enablement, identity, and read visibility. Scope is an optional
/// operator label. Protocol budgets stay out of config and are rejected as
/// unknown fields.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct TracesConfig {
    #[serde(default)]
    pub enabled: bool,
    /// Stable deployment UUID. Required when `enabled` is true.
    #[serde(default)]
    pub server_id: Option<String>,
    /// Optional operator scope label. Not an authorization decision.
    #[serde(default)]
    pub scope: Option<String>,
    /// Serve the `/api/v1/traces` read API to every caller, without a
    /// credential, a binding, or `viewRepo`. Traces Git and every write path
    /// ignore this field and keep their own authorization.
    #[serde(default = "default_traces_public_read")]
    pub public_read: bool,
}

impl Default for TracesConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            server_id: None,
            scope: None,
            public_read: default_traces_public_read(),
        }
    }
}

impl TracesConfig {
    /// Operator deployment UUID from persistent config.
    ///
    /// A fresh load and a config reload both return this stored value. It is
    /// not derived from certificates, credentials, paths, or start count.
    pub fn deployment_server_id(&self) -> Option<&str> {
        match self.server_id.as_deref() {
            Some(id) if !id.is_empty() => Some(id),
            _ => None,
        }
    }
}

/// Fixed traces protocol budgets. Zero-sized and not a `[traces]` field.
/// Later cards add the remaining contract constants. TOML cannot override these.
pub enum TracesProtocolLimits {}

impl TracesProtocolLimits {
    /// `limits.max_object_bytes` from the traces contract.
    pub const MAX_OBJECT_BYTES: u64 = 67_108_864;
    /// `limits.max_metadata_bytes` from the traces contract.
    pub const MAX_METADATA_BYTES: u64 = 1_048_576;
    /// `limits.max_manifest_bytes` from the traces contract.
    pub const MAX_MANIFEST_BYTES: u64 = 1_048_576;
    /// `limits.max_pack_bytes` from the traces contract.
    pub const MAX_PACK_BYTES: u64 = 536_870_912;
    /// `limits.max_decoded_bytes` from the traces contract.
    pub const MAX_DECODED_BYTES: u64 = 1_073_741_824;
    /// `limits.max_objects` from the traces contract.
    pub const MAX_OBJECTS: u64 = 100_000;
    /// `limits.max_new_commits` from the traces contract.
    pub const MAX_NEW_COMMITS: u64 = 10_000;
    /// `limits.max_delta_depth` from the traces contract.
    pub const MAX_DELTA_DEPTH: u64 = 64;
    /// `limits.max_tree_depth` from the traces contract.
    pub const MAX_TREE_DEPTH: u64 = 64;
    /// `limits.ingest_timeout_seconds` from the traces contract.
    pub const INGEST_TIMEOUT_SECONDS: u64 = 300;
    /// `limits.metadata_limit_default` from the traces contract.
    pub const METADATA_LIMIT_DEFAULT: u64 = 50;
    /// `limits.search_limit_default` from the traces contract.
    pub const SEARCH_LIMIT_DEFAULT: u64 = 20;
    /// `limits.metadata_limit_max` from the traces contract.
    pub const METADATA_LIMIT_MAX: u64 = 200;
    /// `limits.search_limit_max` from the traces contract.
    pub const SEARCH_LIMIT_MAX: u64 = 100;
    /// `limits.text_bytes_default` from the traces contract.
    pub const TEXT_BYTES_DEFAULT: u64 = 16_384;
    /// `limits.text_bytes_max` from the traces contract.
    pub const TEXT_BYTES_MAX: u64 = 131_072;
    /// `limits.query_bytes_min` from the traces contract.
    pub const QUERY_BYTES_MIN: u64 = 1;
    /// `limits.query_bytes_max` from the traces contract.
    pub const QUERY_BYTES_MAX: u64 = 256;
    /// `limits.query_timeout_ms` from the traces contract.
    pub const QUERY_TIMEOUT_MS: u64 = 2_000;
    /// `limits.response_bytes_max` from the traces contract.
    pub const RESPONSE_BYTES_MAX: u64 = 1_048_576;
    /// `limits.candidate_fragments_max` from the traces contract.
    pub const CANDIDATE_FRAGMENTS_MAX: u64 = 2_000;
    /// `limits.scan_bytes_max` from the traces contract. Aligned with Libra's
    /// capture bound (16 MiB), so any session Libra can capture also fits the
    /// structured thinking projection.
    pub const SCAN_BYTES_MAX: u64 = 16_777_216;
}

/// `[github_sync]` configuration structure (plan-20260916 GS-03 / GS-20 / GS-26).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct GithubSyncConfig {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub ssh_host: String,
    #[serde(default)]
    pub ssh_user: String,
    #[serde(default)]
    pub ssh_host_key: String,
    #[serde(default)]
    pub ssh_key_ref: String,
    #[serde(default)]
    pub bindings: Vec<GithubSyncBinding>,
    /// Named operator tokens for github_sync operator commands (`OX-03`, Q7).
    /// Empty list denies all operator commands without preventing startup.
    #[serde(default)]
    pub operator_tokens: Vec<GithubSyncOperatorToken>,
    #[serde(default = "default_github_sync_advertise_timeout_seconds")]
    pub advertise_timeout_seconds: u64,
    #[serde(default = "default_github_sync_send_timeout_seconds")]
    pub send_timeout_seconds: u64,
    #[serde(default = "default_github_sync_report_timeout_seconds")]
    pub report_timeout_seconds: u64,
    #[serde(default = "default_github_sync_exit_timeout_seconds")]
    pub exit_timeout_seconds: u64,
    #[serde(default = "default_github_sync_diagnostic_budget_bytes")]
    pub diagnostic_budget_bytes: u64,
    /// Periodic Q4 poll interval in seconds (`OX-55`). Default 60, range 10..=3600,
    /// restart-required on reload.
    #[serde(default = "default_github_sync_poll_interval_seconds")]
    pub poll_interval_seconds: u64,
}

pub const DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS: u64 = 30;
pub const DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS: u64 = 300;
pub const DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS: u64 = 60;
pub const DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS: u64 = 15;
pub const DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES: u64 = 4096;
/// Smallest budget that can still hold the complete `truncated` marker.
pub const MIN_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES: u64 = 9;
pub const DEFAULT_GITHUB_SYNC_POLL_INTERVAL_SECONDS: u64 = 60;
pub const MIN_GITHUB_SYNC_POLL_INTERVAL_SECONDS: u64 = 10;
pub const MAX_GITHUB_SYNC_POLL_INTERVAL_SECONDS: u64 = 3600;

fn default_github_sync_advertise_timeout_seconds() -> u64 {
    DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS
}

fn default_github_sync_send_timeout_seconds() -> u64 {
    DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS
}

fn default_github_sync_report_timeout_seconds() -> u64 {
    DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS
}

fn default_github_sync_exit_timeout_seconds() -> u64 {
    DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS
}

fn default_github_sync_diagnostic_budget_bytes() -> u64 {
    DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES
}

fn default_github_sync_poll_interval_seconds() -> u64 {
    DEFAULT_GITHUB_SYNC_POLL_INTERVAL_SECONDS
}

impl Default for GithubSyncConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            ssh_host: String::new(),
            ssh_user: String::new(),
            ssh_host_key: String::new(),
            ssh_key_ref: String::new(),
            bindings: Vec::new(),
            operator_tokens: Vec::new(),
            advertise_timeout_seconds: DEFAULT_GITHUB_SYNC_ADVERTISE_TIMEOUT_SECONDS,
            send_timeout_seconds: DEFAULT_GITHUB_SYNC_SEND_TIMEOUT_SECONDS,
            report_timeout_seconds: DEFAULT_GITHUB_SYNC_REPORT_TIMEOUT_SECONDS,
            exit_timeout_seconds: DEFAULT_GITHUB_SYNC_EXIT_TIMEOUT_SECONDS,
            diagnostic_budget_bytes: DEFAULT_GITHUB_SYNC_DIAGNOSTIC_BUDGET_BYTES,
            poll_interval_seconds: DEFAULT_GITHUB_SYNC_POLL_INTERVAL_SECONDS,
        }
    }
}

impl GithubSyncConfig {
    /// Constant-time lookup of a presented operator token strictly within
    /// `self.operator_tokens` (`OX-48`, Q7 AC-1/2/3).
    ///
    /// Never consults `git.push_tokens`, session stores, SSH keys, or
    /// `git.push_auth = "none"` anonymous mode.
    pub fn lookup_operator_token(&self, presented: &str) -> Option<&GithubSyncOperatorToken> {
        use sha2::{Digest, Sha256};

        if presented.is_empty() {
            return None;
        }
        let presented_digest: [u8; 32] = Sha256::digest(presented.as_bytes()).into();
        let mut matched: Option<&GithubSyncOperatorToken> = None;
        for candidate in &self.operator_tokens {
            if candidate.token.is_empty() {
                continue;
            }
            let stored_digest: [u8; 32] = Sha256::digest(candidate.token.as_bytes()).into();
            let mut diff = 0u8;
            for (a, b) in presented_digest.iter().zip(stored_digest.iter()) {
                diff |= a ^ b;
            }
            if diff == 0 && matched.is_none() {
                matched = Some(candidate);
            }
        }
        matched
    }
}

/// One monorepo-path → GitHub remote binding (plan-20260916 GS-03).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq, Default)]
pub struct GithubSyncBinding {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub remote: String,
}

/// Closed set of operator actions authorized by `[[github_sync.operator_tokens]]`
/// (`plan-20260920` `OX-03`, Q7 AC-2).
#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[serde(rename_all = "snake_case")]
pub enum GithubSyncOperatorAction {
    Status,
    Abort,
    CursorReset,
    Force,
}

impl GithubSyncOperatorAction {
    pub const ALL: [Self; 4] = [Self::Status, Self::Abort, Self::CursorReset, Self::Force];

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "status" => Some(Self::Status),
            "abort" => Some(Self::Abort),
            "cursor_reset" => Some(Self::CursorReset),
            "force" => Some(Self::Force),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::Abort => "abort",
            Self::CursorReset => "cursor_reset",
            Self::Force => "force",
        }
    }
}

/// Named operator token for `[github_sync]` control commands (`OX-03`, Q7 AC-1/2).
///
/// Fail-closed by construction:
/// - `bindings = ["*"]` covers every configured binding id, but NEVER implies
///   any action.
/// - Omitted or empty `actions` denies every action.
/// - Omitted or empty `bindings` denies every binding.
/// - `Debug` always redacts `token` so raw secrets never appear in diagnostics.
#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Default)]
pub struct GithubSyncOperatorToken {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub token: String,
    #[serde(default)]
    pub bindings: Vec<String>,
    #[serde(default)]
    pub actions: Vec<String>,
}

impl std::fmt::Debug for GithubSyncOperatorToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("GithubSyncOperatorToken")
            .field("name", &self.name)
            .field("token", &"[REDACTED]")
            .field("bindings", &self.bindings)
            .field("actions", &self.actions)
            .finish()
    }
}

impl GithubSyncOperatorToken {
    /// Returns true iff `binding_id` is explicitly covered by `self.bindings`
    /// (exact match or `"*"`). Empty `bindings` denies all bindings.
    pub fn allows_binding(&self, binding_id: &str) -> bool {
        self.bindings
            .iter()
            .any(|entry| entry == "*" || entry == binding_id)
    }

    /// Returns true iff `action` is explicitly listed in `self.actions`.
    /// `bindings = ["*"]` never implies any action; empty `actions` denies all.
    pub fn allows_action(&self, action: GithubSyncOperatorAction) -> bool {
        self.actions
            .iter()
            .any(|entry| GithubSyncOperatorAction::parse(entry) == Some(action))
    }

    /// Returns true iff BOTH `binding_id` and `action` are in scope (`OX-03`).
    pub fn authorizes(&self, binding_id: &str, action: GithubSyncOperatorAction) -> bool {
        self.allows_binding(binding_id) && self.allows_action(action)
    }
}

/// Enable repository artifact storage by default for existing deployments.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(default)]
pub struct ArtifactsConfig {
    pub enabled: bool,
}

impl Default for ArtifactsConfig {
    fn default() -> Self {
        Self { enabled: true }
    }
}

fn default_oci_enabled() -> bool {
    true
}

/// Default per-request OCI upload body limit (1 GiB).
pub const DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES: u64 = 1024 * 1024 * 1024;

fn default_oci_max_upload_chunk_bytes() -> u64 {
    DEFAULT_OCI_MAX_UPLOAD_CHUNK_BYTES
}

/// OCI Distribution (container registry) settings (ADR-DR-01).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct OciConfig {
    /// Mount `/v2` when true (both storage-only and review deployments).
    /// Default `true`; set to `false` to explicitly disable the OCI surface.
    #[serde(default = "default_oci_enabled")]
    pub enabled: bool,
    /// Mount `/api/v1/user/token*` and switch storage-only browser session
    /// resolution to `WebsiteSessionStore` when true AND `enabled=true` AND
    /// `[oauth].website_api_base_url` is non-empty (ADR-OCR-03). Default
    /// `false`. Does not change whether `/v2` accepts `access_token`.
    #[serde(default)]
    pub accept_user_tokens: bool,
    /// Largest body accepted by one blob upload request (PATCH chunk,
    /// monolithic `POST ?digest=`, or trailing body on the completing PUT).
    /// The body is buffered in memory, so this also bounds per-request
    /// memory. Default 1 GiB; must be greater than 0. Restart-required.
    #[serde(default = "default_oci_max_upload_chunk_bytes")]
    pub max_upload_chunk_bytes: u64,
}

impl OciConfig {
    /// [`Self::max_upload_chunk_bytes`] as a `usize` body limit.
    pub fn max_upload_chunk(&self) -> usize {
        usize::try_from(self.max_upload_chunk_bytes).unwrap_or(usize::MAX)
    }
}

impl Default for OciConfig {
    fn default() -> Self {
        Self {
            enabled: default_oci_enabled(),
            accept_user_tokens: false,
            max_upload_chunk_bytes: default_oci_max_upload_chunk_bytes(),
        }
    }
}

/// Storage-only committed-write outbound emitter settings (ADR-WH-01).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct StorageEventsConfig {
    /// Attempt outbound delivery when true AND `git.storage_only()`.
    #[serde(default)]
    pub enabled: bool,
    /// Opaque installation namespace for `repo.push` event ids. Required
    /// when `enabled=true`; never auto-generated.
    #[serde(default)]
    pub installation_id: Option<String>,
    #[serde(default = "default_storage_events_max_in_flight")]
    pub max_in_flight: u32,
    #[serde(default = "default_storage_events_connect_timeout_seconds")]
    pub connect_timeout_seconds: u64,
    #[serde(default = "default_storage_events_request_timeout_seconds")]
    pub request_timeout_seconds: u64,
    #[serde(default = "default_storage_events_shutdown_grace_seconds")]
    pub shutdown_grace_seconds: u64,
    #[serde(default)]
    pub targets: Vec<StorageEventsTargetConfig>,
}

impl Default for StorageEventsConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            installation_id: None,
            max_in_flight: default_storage_events_max_in_flight(),
            connect_timeout_seconds: default_storage_events_connect_timeout_seconds(),
            request_timeout_seconds: default_storage_events_request_timeout_seconds(),
            shutdown_grace_seconds: default_storage_events_shutdown_grace_seconds(),
            targets: Vec::new(),
        }
    }
}

fn default_storage_events_max_in_flight() -> u32 {
    16
}

fn default_storage_events_connect_timeout_seconds() -> u64 {
    2
}

fn default_storage_events_request_timeout_seconds() -> u64 {
    5
}

fn default_storage_events_shutdown_grace_seconds() -> u64 {
    5
}

/// One static outbound target. `secret_ref` is stored opaque here; WH-11
/// resolves it at startup when enabled.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct StorageEventsTargetConfig {
    pub id: String,
    pub url: String,
    pub secret_ref: String,
    pub events: Vec<String>,
    #[serde(default)]
    pub git_paths: Vec<String>,
    #[serde(default)]
    pub oci_repositories: Vec<String>,
    #[serde(default)]
    pub lfs_paths: Vec<String>,
    #[serde(default)]
    pub include_unscoped_lfs: bool,
}
#[derive(Deserialize, Debug, Clone)]
pub struct VaultBootstrapConfig {
    pub database: DbConfig,
    #[serde(default)]
    pub vault: VaultConfig,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct LogConfig {
    pub level: String,
    pub print_std: bool,
    /// Output format selected at startup.
    #[serde(default = "default_log_format")]
    pub format: String,
    /// Whether to enable ANSI colors for text logs on stdout.
    #[serde(default = "default_with_ansi")]
    pub with_ansi: bool,
}

impl Default for LogConfig {
    fn default() -> Self {
        Self {
            level: String::from("info"),
            print_std: true,
            format: default_log_format(),
            with_ansi: true,
        }
    }
}

fn default_log_format() -> String {
    "text".to_owned()
}

fn default_with_ansi() -> bool {
    true
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct DbConfig {
    pub db_type: String,
    pub db_url: String,
    pub max_connection: u32,
    pub min_connection: u32,
    pub acquire_timeout: u64,
    pub connect_timeout: u64,
    pub sqlx_logging: bool,
    #[serde(default = "default_true")]
    pub auto_migrate: bool,
}

fn default_true() -> bool {
    true
}

impl Default for DbConfig {
    fn default() -> Self {
        Self {
            db_type: String::from("postgres"),
            db_url: String::from("postgres://localhost:5432/mega"),
            max_connection: 16,
            min_connection: 8,
            acquire_timeout: 5,
            connect_timeout: 5,
            sqlx_logging: false,
            auto_migrate: true,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq, Default)]
#[serde(rename_all = "lowercase")]
pub enum MonoObjectFormat {
    #[default]
    #[serde(alias = "sha-1")]
    Sha1,
    #[serde(alias = "sha-256")]
    Sha256,
    Blake3,
}

impl MonoObjectFormat {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Sha1 => "sha1",
            Self::Sha256 => "sha256",
            Self::Blake3 => "blake3",
        }
    }

    pub fn hash_kind(self) -> Result<HashKind, MegaError> {
        match self {
            Self::Sha1 => Ok(HashKind::Sha1),
            Self::Sha256 => Ok(HashKind::Sha256),
            Self::Blake3 => Ok(HashKind::Blake3),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq, Default)]
#[serde(rename_all = "lowercase")]
pub enum PushPolicy {
    /// Review morphology: push does not enter MonoWriteQueue (CL pipeline).
    Review,
    /// Trunk morphology (default): push enters MonoWriteQueue. Requires an
    /// explicit `git.push_auth`.
    #[default]
    Trunk,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct MonoConfig {
    pub import_dir: PathBuf,
    pub admin: Vec<String>,
    pub root_dirs: Vec<String>,
    #[serde(default)]
    pub object_format: MonoObjectFormat,
    #[serde(default)]
    pub rename: RenameConfig,
    /// Runtime push morphology. Default `trunk` (storage-only); `review`
    /// keeps the CL pipeline. Restart-required; fail-closed startup checks
    /// live in [`crate::config::validate`].
    #[serde(default)]
    pub push_policy: PushPolicy,
    /// Trunk-only first-parent chain bound (ADR-TP-17). Review morphology
    /// keeps [`crate::ceres::merge_checker::MAX_CL_CHAIN_COMMITS`].
    #[serde(default = "default_max_push_commits")]
    pub max_push_commits: usize,
}

pub const DEFAULT_MAX_PUSH_COMMITS: usize = 250;

fn default_max_push_commits() -> usize {
    DEFAULT_MAX_PUSH_COMMITS
}

impl Default for MonoConfig {
    fn default() -> Self {
        Self {
            import_dir: PathBuf::from("/third-party"),
            admin: vec!["admin".to_string()],
            root_dirs: vec![
                "third-party".to_string(),
                "toolchains".to_string(),
                "project".to_string(),
                "doc".to_string(),
                "release".to_string(),
            ],
            object_format: MonoObjectFormat::default(),
            rename: RenameConfig::default(),
            push_policy: PushPolicy::default(),
            max_push_commits: default_max_push_commits(),
        }
    }
}

impl PushPolicy {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Review => "review",
            Self::Trunk => "trunk",
        }
    }
}

impl MonoConfig {
    pub fn object_hash_kind(&self) -> Result<HashKind, MegaError> {
        self.object_format.hash_kind()
    }

    pub fn ensure_normal_service_object_format(&self) -> Result<(), MegaError> {
        match self.object_format {
            MonoObjectFormat::Sha1 | MonoObjectFormat::Sha256 | MonoObjectFormat::Blake3 => {
                self.object_hash_kind().map(|_| ())
            }
        }
    }
}

/// Periodic garbage collection for repo artifact blobs (`artifact_objects`) per
/// `docs/artifacts-protocol.md` §10.6 (unreferenced `oid` + optional `last_seen_at` grace).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct ArtifactGcConfig {
    #[serde(default)]
    pub enable: bool,
    #[serde(default = "default_artifacts_gc_interval_secs")]
    pub interval_secs: u64,
    /// Skip rows whose `last_seen_at` is newer than `now - grace_secs` (reduces races with in-flight commits).
    #[serde(default = "default_artifacts_gc_grace_secs")]
    pub grace_secs: u64,
    #[serde(default = "default_artifacts_gc_batch_limit")]
    pub batch_limit: u64,
}

fn default_artifacts_gc_interval_secs() -> u64 {
    3600
}

fn default_artifacts_gc_grace_secs() -> u64 {
    86_400
}

fn default_artifacts_gc_batch_limit() -> u64 {
    100
}

impl Default for ArtifactGcConfig {
    fn default() -> Self {
        Self {
            enable: false,
            interval_secs: default_artifacts_gc_interval_secs(),
            grace_secs: default_artifacts_gc_grace_secs(),
            batch_limit: default_artifacts_gc_batch_limit(),
        }
    }
}

/// P0 configuration for deterministic history projections.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct ViewsConfig {
    #[serde(default = "default_views_enabled")]
    pub enabled: bool,
    #[serde(default = "default_views_worker_interval_secs")]
    pub worker_interval_secs: u64,
    #[serde(default = "default_views_batch_size")]
    pub batch_size: u64,
    #[serde(default = "default_views_max_append_walk")]
    pub max_append_walk: u64,
    #[serde(default = "default_views_sync_catch_up_commits")]
    pub sync_catch_up_commits: u64,
    #[serde(default = "default_views_max_filters")]
    pub max_filters: u64,
    #[serde(default = "default_views_max_concurrent_cold_starts")]
    pub max_concurrent_cold_starts: u64,
    #[serde(default = "default_views_register_rate_per_token")]
    pub register_rate_per_token: u64,
    #[serde(default = "default_views_allow_anonymous_register")]
    pub allow_anonymous_register: bool,
}

fn default_views_enabled() -> bool {
    false
}

fn default_views_worker_interval_secs() -> u64 {
    10
}

fn default_views_batch_size() -> u64 {
    1_000
}

fn default_views_max_append_walk() -> u64 {
    1_000
}

fn default_views_sync_catch_up_commits() -> u64 {
    64
}

fn default_views_max_filters() -> u64 {
    100
}

fn default_views_max_concurrent_cold_starts() -> u64 {
    2
}

fn default_views_register_rate_per_token() -> u64 {
    10
}

fn default_views_allow_anonymous_register() -> bool {
    false
}

impl Default for ViewsConfig {
    fn default() -> Self {
        Self {
            enabled: default_views_enabled(),
            worker_interval_secs: default_views_worker_interval_secs(),
            batch_size: default_views_batch_size(),
            max_append_walk: default_views_max_append_walk(),
            sync_catch_up_commits: default_views_sync_catch_up_commits(),
            max_filters: default_views_max_filters(),
            max_concurrent_cold_starts: default_views_max_concurrent_cold_starts(),
            register_rate_per_token: default_views_register_rate_per_token(),
            allow_anonymous_register: default_views_allow_anonymous_register(),
        }
    }
}

pub const DEFAULT_NOTIFICATION_DELIVERY_MODE: &str = "in_app";

/// Global notification subsystem configuration.
///
/// This is the global layer above per-user DB preferences (docs/notification.md
/// phase 5): a global kill switch. Per-user delivery defaults live on the
/// settings row until RM-02D.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct NotificationConfig {
    /// Global kill switch. When false notification delivery is gated off
    /// regardless of per-user prefs. Hot-reloadable (read live from config
    /// snapshot by the active notification service).
    #[serde(default = "default_notification_enabled")]
    pub enabled: bool,
    /// Optional generic outbound webhook channel (docs/notification.md phase 3).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub webhook: Option<WebhookConfig>,
}

/// Generic outbound webhook delivery channel (docs/notification.md phase 3).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq, Default)]
pub struct WebhookConfig {
    #[serde(default)]
    pub enabled: bool,
    /// Destination URL. Operator-trusted, non-secret (unlike a Slack webhook
    /// URL); required when `enabled` is true.
    #[serde(default)]
    pub url: String,
    /// Optional bearer token SecretRef sent as `Authorization: Bearer <token>`;
    /// namespace `vault://secret/config/<profile>/notification/webhook/token#<field>`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token_ref: Option<secret::SecretRef>,
}

fn default_notification_enabled() -> bool {
    true
}

impl Default for NotificationConfig {
    fn default() -> Self {
        Self {
            enabled: default_notification_enabled(),
            webhook: None,
        }
    }
}

/// Vault key location and secret-access auditing.
#[derive(Serialize, Deserialize, Debug, Clone, Default, PartialEq, Eq)]
pub struct VaultConfig {
    #[serde(default, deserialize_with = "deserialize_core_key_path")]
    pub core_key_path: Option<PathBuf>,
    #[serde(default)]
    pub audit: VaultAuditConfig,
}

fn deserialize_core_key_path<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<PathBuf>, D::Error> {
    let path = Option::<PathBuf>::deserialize(deserializer)?;
    super::validate::validate_core_key_path(path.as_deref()).map_err(serde::de::Error::custom)?;
    Ok(path)
}

/// OAuth / browser-facing HTTP settings.
///
/// Strongly-typed home for website Better Auth integration and the HTTP CORS
/// allow-list consumed by the API server's `CorsLayer`. See
/// `docs/refactoring/website-auth.md`.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct OAuthConfig {
    /// Browser origins allowed by CORS (e.g. `https://app.example.com`). Each
    /// entry must be a valid HTTP header value; an empty list keeps the server's
    /// built-in defaults. Overridable via `MEGA_OAUTH__ALLOWED_CORS_ORIGINS`
    /// (comma-separated list).
    #[serde(default)]
    pub allowed_cors_origins: Vec<String>,
    /// Base URL of the website Better Auth API (scheme + host[:port], no path).
    /// Required for `service http`; validated fail-closed by `config validate`.
    #[serde(default)]
    pub website_api_base_url: String,
    /// Session cookie names tried in order when introspecting browser sessions.
    #[serde(default = "default_session_cookie_names")]
    pub session_cookie_names: Vec<String>,
    #[serde(default, deserialize_with = "deserialize_optional_admin_token")]
    pub internal_admin_token: Option<secret::SecretString>,
}

fn deserialize_optional_admin_token<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<secret::SecretString>, D::Error> {
    let value = Option::<secret::SecretString>::deserialize(deserializer)?;
    Ok(value.filter(|token| !token.expose_secret().is_empty()))
}

fn default_session_cookie_names() -> Vec<String> {
    vec![
        "better-auth.session_token".to_string(),
        "__Secure-better-auth.session_token".to_string(),
    ]
}

impl Default for OAuthConfig {
    fn default() -> Self {
        Self {
            allowed_cors_origins: Vec::new(),
            website_api_base_url: String::new(),
            session_cookie_names: default_session_cookie_names(),
            internal_admin_token: None,
        }
    }
}

/// Supported vault audit sinks (docs/vault.md stage H).
pub const VAULT_AUDIT_SINKS: &[&str] = &["tracing", "file"];

/// Secret-access audit settings (docs/vault.md stage H).
///
/// `enabled` defaults to on, so deployments audit by default; setting it false
/// opts out of emitting per-access records. `sink` selects the destination:
/// `"tracing"` (default; the infallible `vault_audit` tracing target) or
/// `"file"` (a durable append-only JSONL log at `file_path`, fsync'd per record).
/// `fail_closed` makes a failed audit-record write fail the secret operation
/// (non-repudiation over availability); it only matters for fallible sinks
/// (`file`) — the `tracing` sink never fails. Audit records carry the operation,
/// logical secret name, outcome and caller only — never the secret value.
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct VaultAuditConfig {
    #[serde(default = "default_vault_audit_enabled")]
    pub enabled: bool,
    /// `"tracing"` (default) or `"file"`.
    #[serde(default = "default_vault_audit_sink")]
    pub sink: String,
    /// Durable append-only JSONL audit log path; required when `sink = "file"`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file_path: Option<PathBuf>,
    /// Fail the secret operation if the audit record cannot be written
    /// (default `false` = fail-open).
    #[serde(default)]
    pub fail_closed: bool,
}

fn default_vault_audit_enabled() -> bool {
    true
}

fn default_vault_audit_sink() -> String {
    "tracing".to_string()
}

impl Default for VaultAuditConfig {
    fn default() -> Self {
        Self {
            enabled: default_vault_audit_enabled(),
            sink: default_vault_audit_sink(),
            file_path: None,
            fail_closed: false,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct RenameConfig {
    #[serde(default = "default_rename_similarity_threshold")]
    pub similarity_threshold: u8,
    #[serde(default = "default_rename_limit")]
    pub rename_limit: usize,
}

fn default_rename_similarity_threshold() -> u8 {
    50
}

fn default_rename_limit() -> usize {
    1000
}

impl Default for RenameConfig {
    fn default() -> Self {
        Self {
            similarity_threshold: default_rename_similarity_threshold(),
            rename_limit: default_rename_limit(),
        }
    }
}
#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct PackConfig {
    #[serde(deserialize_with = "string_or_usize")]
    pub pack_decode_mem_size: String,
    #[serde(deserialize_with = "string_or_usize")]
    pub pack_decode_disk_size: String,
    pub pack_decode_cache_path: PathBuf,
    pub clean_cache_after_decode: bool,
    pub channel_message_size: usize,
    /// Max concurrent `save_entry` batches during receive-pack.
    /// Set to 0 to disable the limit (unbounded).
    #[serde(default = "default_save_entry_concurrency")]
    pub save_entry_concurrency: usize,
}

impl Default for PackConfig {
    fn default() -> Self {
        Self {
            pack_decode_mem_size: "4G".to_string(),
            pack_decode_disk_size: "20%".to_string(),
            pack_decode_cache_path: mega_cache().join("pack_decode_cache"),
            clean_cache_after_decode: true,
            channel_message_size: 1_000_000,
            save_entry_concurrency: default_save_entry_concurrency(),
        }
    }
}

fn default_save_entry_concurrency() -> usize {
    1
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct RedisConfig {
    pub url: String,
}

impl Default for RedisConfig {
    fn default() -> Self {
        Self {
            url: String::from("redis://127.0.0.1:6379"),
        }
    }
}

fn string_or_usize<'deserialize, D>(deserializer: D) -> Result<String, D::Error>
where
    D: Deserializer<'deserialize>,
{
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum StringOrUSize {
        String(String),
        USize(usize),
    }

    Ok(match StringOrUSize::deserialize(deserializer)? {
        StringOrUSize::String(v) => v,
        StringOrUSize::USize(v) => v.to_string(),
    })
}

impl PackConfig {
    /// Converts a size string to bytes
    /// Supports formats:
    /// - Bytes with units: "1MB", "2MiB", "3GB", "4GiB"
    /// - Percentage of total memory: "1%", "50%"
    /// - Decimal ratio of total memory: "0.01", "0.5"
    /// - For compatibility: Any integer greater than or equal to 1, for example "1" will be interpreted as 1Gib.
    ///
    /// # Examples
    /// ```
    /// use mega2_core::config::PackConfig;
    ///
    /// assert_eq!(PackConfig::get_size_from_str("1MB", || Ok(1 * 1000 * 1000)).unwrap(), 1 * 1000 * 1000);
    /// assert_eq!(PackConfig::get_size_from_str("2MiB", || Ok(2 * 1024 * 1024)).unwrap(), 2 * 1024 * 1024);
    /// assert_eq!(PackConfig::get_size_from_str("3GB", || Ok(3 * 1000 * 1000 * 1000)).unwrap(), 3 * 1000 * 1000 * 1000);
    /// assert_eq!(PackConfig::get_size_from_str("4GiB", || Ok(4 * 1024 * 1024 * 1024)).unwrap(), 4 * 1024 * 1024 * 1024);
    /// assert_eq!(PackConfig::get_size_from_str("4G", || Ok(4 * 1024 * 1024 * 1024)).unwrap(), 4 * 1024 * 1024 * 1024);
    /// assert_eq!(PackConfig::get_size_from_str("1%", || Ok(100)).unwrap(), 1);
    /// assert_eq!(PackConfig::get_size_from_str("50%", || Ok(100)).unwrap(), 50);
    /// assert_eq!(PackConfig::get_size_from_str("0.01", || Ok(100)).unwrap(), 1);
    /// assert_eq!(PackConfig::get_size_from_str("0.5", || Ok(100)).unwrap(), 50);
    /// assert_eq!(PackConfig::get_size_from_str("1", || Ok(100)).unwrap(), 1 * 1024 * 1024 * 1024);
    /// ```
    /// # Notes
    /// - fn_get_total_capacity is a function that returns the total memory capacity in bytes.
    ///   If the function fails, it returns a String error message.
    pub fn get_size_from_str(
        size_str: &str,
        fn_get_total_capacity: fn() -> Result<usize, String>,
    ) -> Result<usize, String> {
        let size_str = size_str.trim();

        // Try to parse as percentage or decimal ratio
        if size_str.ends_with('%') {
            let percentage: f64 = size_str
                .trim_end_matches('%')
                .parse()
                .map_err(|_| format!("Invalid percentage: {size_str}"))?;
            let total_mem = fn_get_total_capacity()?;

            return Ok((total_mem as f64 * percentage / 100.0) as usize);
        }

        let ratio_result = size_str.parse::<f64>();
        if let Ok(ratio) = ratio_result
            && ratio > 0.0
            && ratio < 1.0
        {
            let total_mem = fn_get_total_capacity()?;

            return Ok((total_mem as f64 * ratio) as usize);
        }

        // Parse size with units
        let mut chars = size_str.chars().peekable();
        let mut number = String::new();

        // Parse the numeric part
        while let Some(&c) = chars.peek() {
            if c.is_ascii_digit() || c == '.' {
                number.push(c);
                chars.next();
            } else {
                break;
            }
        }

        let value: f64 = number
            .parse()
            .map_err(|_| format!("Invalid size: {size_str}"))?;
        let unit = chars.collect::<String>().to_uppercase();

        // For compatibility,
        // old configuration files use integer and use GiB as the default unit.
        if unit.is_empty() {
            return Ok((value * 1024.0 * 1024.0 * 1024.0) as usize);
        }

        let bytes = match unit.as_str() {
            "B" => value,
            "KB" => value * 1_000.0,
            "MB" => value * 1_000.0 * 1_000.0,
            "GB" => value * 1_000.0 * 1_000.0 * 1_000.0,
            "TB" => value * 1_000.0 * 1_000.0 * 1_000.0 * 1_000.0,
            "KIB" | "K" => value * 1_024.0,
            "MIB" | "M" => value * 1_024.0 * 1_024.0,
            "GIB" | "G" => value * 1_024.0 * 1_024.0 * 1_024.0,
            "TIB" | "T" => value * 1_099_511_627_776.0,
            _ => Err(format!("Invalid unit: {unit}"))?,
        };

        Ok(bytes as usize)
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, Default)]
pub struct LFSConfig {
    pub local: LFSLocalConfig,
    pub ssh: LFSSshConfig,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct LFSLocalConfig {
    pub lfs_file_path: PathBuf,
}

impl Default for LFSLocalConfig {
    fn default() -> Self {
        Self {
            lfs_file_path: mega_base().join("lfs"),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct LFSSshConfig {
    pub http_url: String,
}

impl Default for LFSSshConfig {
    fn default() -> Self {
        Self {
            http_url: "http://localhost:8000".to_string(),
        }
    }
}

/// MST/2 snapshot feature flags (default off; spec 00 §6 rollout).
#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(default)]
pub struct Mst2Config {
    /// Allow the deployment reader to resolve exact, published build commits.
    /// This opt-in provisional profile excludes ordinary session readers.
    pub fixed_build_views: bool,
    /// Single-host S3-compatible builds can keep bounded, sealed receipts
    /// on the persistent local data volume. Source ranges stay remote.
    pub local_build_receipts: bool,
    /// Startup-only budget for disposable encoded frames. Zero disables caching.
    pub frame_cache_bytes: usize,
    /// Use an existing local directory for anonymous sealed files instead of RAM.
    pub frame_cache_dir: Option<PathBuf>,
    /// Admission and speculative metadata work are disabled by default.
    #[serde(default)]
    pub scheduling_enabled: bool,
    #[serde(default)]
    pub region_hints_enabled: bool,
    #[serde(default)]
    pub prefetch_streams: usize,
    /// Inherits the container default of one when absent.
    pub hydrate_reserved_streams: usize,
    /// Opaque deployment epoch pinned to each lease. Change to revoke old leases.
    pub authorization_epoch: String,
    /// Monotonic writer fencing epoch for MST/2 publication writers (spec 09 §9).
    /// Must match or exceed the stored `mst2_namespace_seq.epoch` / `mst2_native_head.writer_epoch`.
    #[serde(default = "default_mst2_writer_epoch")]
    pub writer_epoch: u64,
    /// Startup-only typed projection diagnostics, independent of log.level.
    #[serde(default)]
    pub projection_observation_enabled: bool,
    /// Master switch for the `/api/v2/snapshots` surface.
    #[serde(default)]
    pub enabled: bool,
    /// Stable deployment identity used in ServingDescriptors (spec 03 §2).
    /// Required when `enabled`; must parse as a UUID.
    #[serde(default)]
    pub instance_uuid: Option<String>,
    /// Master switch for the T05 atomic-publication coordinator
    /// (prepare→publish/outbox). Default off; see spec 09 §9. When off,
    /// the surface stays in its provisional per-tip sequence mode.
    #[serde(default)]
    pub publication_enabled: bool,
    /// Bearer token required on every snapshot endpoint except
    /// `capabilities` (spec 04 §1). Mandatory when `mst2.enabled = true`
    /// under `monorepo.push_policy = "review"` (BRH-21); under
    /// `storage-only` (`push_policy = "trunk"`), leaving it unset keeps the
    /// unauthenticated lab-only mode for local evaluation stacks only.
    #[serde(default)]
    pub auth_token: Option<secret::SecretString>,
    /// Which reclamation this deployment can prove safe (spec 10 §7).
    /// Startup-only. `derived_and_shared_git` needs a wired `GitRetentionPort`.
    #[serde(default)]
    pub reclamation_mode: Mst2ReclamationMode,
    /// Startup-only ceiling on retained MST/2 bytes. When set, a new prepare
    /// that would exceed it is refused with a space-pressure error instead of
    /// reclaiming data an active lease still covers. Unset means unlimited.
    #[serde(default)]
    pub max_retention_bytes: Option<u64>,
}

/// Reclamation capability of a deployment (spec 10 §7).
#[derive(Serialize, Deserialize, Debug, Clone, Copy, Default, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Mst2ReclamationMode {
    /// Only MST/2-derived data (frames, temp files, metadata graph) is
    /// reclaimed; shared Git raw blobs are never deleted.
    #[default]
    DerivedOnly,
    /// Shared Git raw blobs may also be deleted, each only after the
    /// bidirectional `GitRetentionPort` proves no MST/2 reference remains.
    DerivedAndSharedGit,
}

fn default_mst2_writer_epoch() -> u64 {
    1
}

impl Mst2Config {
    pub(crate) const DATA_STREAMS: usize = 8;
    pub(crate) const MAX_PREFETCH_STREAMS: usize = 4;
}

impl Default for Mst2Config {
    fn default() -> Self {
        Self {
            authorization_epoch: "1".into(),
            fixed_build_views: false,
            local_build_receipts: false,
            frame_cache_bytes: 0,
            frame_cache_dir: None,
            writer_epoch: default_mst2_writer_epoch(),
            projection_observation_enabled: false,
            scheduling_enabled: false,
            region_hints_enabled: false,
            prefetch_streams: 0,
            hydrate_reserved_streams: 1,
            enabled: false,
            instance_uuid: None,
            publication_enabled: false,
            auth_token: None,
            reclamation_mode: Mst2ReclamationMode::DerivedOnly,
            max_retention_bytes: None,
        }
    }
}

impl Mst2Config {
    /// Returns the validated signed writer epoch (`>= 1`) for PostgreSQL storage calls.
    pub fn writer_epoch_i64(&self) -> i64 {
        i64::try_from(self.writer_epoch)
            .ok()
            .filter(|epoch| *epoch > 0)
            .unwrap_or(i64::MAX)
    }
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct BlameConfig {
    /// Maximum number of lines before considering a file as large
    pub max_lines_threshold: usize,
    /// Maximum file size in bytes before considering a file as large
    #[serde(deserialize_with = "string_or_usize")]
    pub max_size_threshold: String,
    /// Default chunk size for streaming operations when processing large files
    pub default_chunk_size: usize,
    /// Maximum number of commits to process in memory at once during blame traversal
    pub max_commits_in_memory: usize,
    /// Enable caching of intermediate blame results for better performance
    pub enable_caching: bool,
}

impl Default for BlameConfig {
    fn default() -> Self {
        Self {
            max_lines_threshold: 5000,
            max_size_threshold: "1MB".to_string(),
            default_chunk_size: 100,
            max_commits_in_memory: 50,
            enable_caching: true,
        }
    }
}

impl BlameConfig {
    /// Converts the max_size_threshold string to bytes using the same logic as PackConfig
    pub fn get_max_size_bytes(&self) -> Result<usize, String> {
        PackConfig::get_size_from_str(&self.max_size_threshold, || {
            // Default to 8GB total memory for calculation if needed
            Ok(8 * 1024 * 1024 * 1024)
        })
    }
}

/// Buck upload API configuration
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct BuckConfig {
    /// Session timeout in seconds (default: 3600 = 1 hour)
    #[serde(default = "default_session_timeout")]
    pub session_timeout: u64,

    /// Maximum file size (default: "100MB")
    #[serde(default = "default_max_file_size")]
    pub max_file_size: String,

    /// Maximum number of files per session (default: 1000)
    #[serde(default = "default_max_files")]
    pub max_files: u32,

    /// Maximum concurrent uploads (default: 5) - returned to client as suggestion.
    /// Recommended range: 1-100. Values above 1000 are rejected to avoid overload.
    #[serde(default = "default_max_concurrent_uploads")]
    pub max_concurrent_uploads: u32,

    /// Global upload concurrency limit (default: 50)
    /// Controls the total number of concurrent upload requests
    #[serde(default = "default_upload_concurrency_limit")]
    pub upload_concurrency_limit: u32,

    /// Large file concurrency limit (default: 10)
    /// Controls the number of concurrent large file uploads to prevent memory exhaustion
    #[serde(default = "default_large_file_concurrency_limit")]
    pub large_file_concurrency_limit: u32,

    /// Large file threshold (default: "1MB")
    /// Files larger than this are considered "large" and subject to additional concurrency limits
    #[serde(default = "default_large_file_threshold")]
    pub large_file_threshold: String,

    /// Enable session cleanup task (default: true)
    #[serde(default = "default_enable_session_cleanup")]
    pub enable_session_cleanup: bool,

    /// Cleanup task interval in seconds (default: 300 = 5 minutes)
    #[serde(default = "default_cleanup_interval")]
    pub cleanup_interval: u64,

    /// Retention days for completed sessions (default: 7 days)
    /// Completed sessions older than this will be deleted along with their file records
    #[serde(default = "default_completed_retention_days")]
    pub completed_retention_days: u32,
}

fn default_session_timeout() -> u64 {
    3600
}
fn default_max_file_size() -> String {
    "100MB".to_string()
}
fn default_max_files() -> u32 {
    1000
}
fn default_max_concurrent_uploads() -> u32 {
    5
}
fn default_upload_concurrency_limit() -> u32 {
    50
}
fn default_large_file_concurrency_limit() -> u32 {
    10
}
fn default_large_file_threshold() -> String {
    "1MB".to_string()
}
fn default_enable_session_cleanup() -> bool {
    true
}
fn default_cleanup_interval() -> u64 {
    300
}
fn default_completed_retention_days() -> u32 {
    7
}

impl BuckConfig {
    /// Parse max_file_size string to bytes
    /// Returns the size in bytes, or an error message if parsing fails
    pub fn get_max_file_size_bytes(&self) -> Result<u64, String> {
        PackConfig::get_size_from_str(&self.max_file_size, || Ok(0)).map(|v| v as u64)
    }

    /// Parse large_file_threshold string to bytes
    /// Returns the size in bytes, or an error message if parsing fails
    pub fn get_large_file_threshold_bytes(&self) -> Result<u64, String> {
        PackConfig::get_size_from_str(&self.large_file_threshold, || Ok(0)).map(|v| v as u64)
    }

    /// Validate configuration values
    ///
    /// # Returns
    /// * `Ok(())` - All values are valid
    /// * `Err(String)` - Error message describing the validation failure
    pub fn validate(&self) -> Result<(), String> {
        if self.max_concurrent_uploads < 1 {
            return Err(format!(
                "max_concurrent_uploads must be >= 1, got {}",
                self.max_concurrent_uploads
            ));
        }

        if self.max_concurrent_uploads > 1000 {
            return Err(format!(
                "max_concurrent_uploads must be <= 1000, got {}",
                self.max_concurrent_uploads
            ));
        }

        if self.upload_concurrency_limit < 1 {
            return Err(format!(
                "upload_concurrency_limit must be >= 1, got {}",
                self.upload_concurrency_limit
            ));
        }

        if self.large_file_concurrency_limit < 1 {
            return Err(format!(
                "large_file_concurrency_limit must be >= 1, got {}",
                self.large_file_concurrency_limit
            ));
        }

        if self.max_files == 0 {
            return Err(format!("max_files must be > 0, got {}", self.max_files));
        }

        if self.session_timeout == 0 {
            return Err(format!(
                "session_timeout must be > 0, got {}",
                self.session_timeout
            ));
        }

        if self.cleanup_interval == 0 {
            return Err(format!(
                "cleanup_interval must be > 0, got {}",
                self.cleanup_interval
            ));
        }

        Ok(())
    }
}

impl Default for BuckConfig {
    fn default() -> Self {
        Self {
            session_timeout: default_session_timeout(),
            max_file_size: default_max_file_size(),
            max_files: default_max_files(),
            max_concurrent_uploads: default_max_concurrent_uploads(),
            upload_concurrency_limit: default_upload_concurrency_limit(),
            large_file_concurrency_limit: default_large_file_concurrency_limit(),
            large_file_threshold: default_large_file_threshold(),
            enable_session_cleanup: default_enable_session_cleanup(),
            cleanup_interval: default_cleanup_interval(),
            completed_retention_days: default_completed_retention_days(),
        }
    }
}

/// Git protocol settings (docs/refactoring/protocol.md Stage 4).
///
/// Controls whether anonymous (unauthenticated) clients may clone/fetch
/// repositories via upload-pack. When `anonymous_access` is `false`, every
/// upload-pack request must carry a valid Bearer or Basic token (HTTP) or a
/// successful SSH session (review UserStorage publickey; storage-only password
/// is SP-02).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct GitConfig {
    /// Allow anonymous (unauthenticated) clone/fetch via upload-pack.
    /// Defaults to `true` (backwards compatible).
    #[serde(default = "default_git_anonymous_access")]
    pub anonymous_access: bool,
    /// Omitted = existing OAuth/UserStorage chain (review-only). Explicit
    /// `"token"` / `"none"` is storage-only and requires `push_policy=trunk`.
    #[serde(default)]
    pub push_auth: Option<PushAuth>,
    /// Static push tokens for `push_auth = "token"`. `paths` omitted means
    /// the whole repository. Restart-required.
    #[serde(default)]
    pub push_tokens: Vec<PushTokenConfig>,
    /// SSH receive-pack. Storage-only (`push_auth` set) requires this to be
    /// explicitly `false`. Omitted in review/OAuth form keeps today's SSH push.
    #[serde(default)]
    pub ssh_receive_pack: Option<bool>,
}

/// Storage-only git HTTP push authentication (TP-15 config surface; TP-19
/// implements the authenticator).
#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum PushAuth {
    Token,
    None,
}

impl PushAuth {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Token => "token",
            Self::None => "none",
        }
    }
}

impl GitConfig {
    /// Explicit `push_auth` selects the storage-only HTTP/SSH form.
    pub fn storage_only(&self) -> bool {
        self.push_auth.is_some()
    }

    /// SSH receive-pack is a review/OAuth channel. Storage-only never exposes
    /// it; `ssh_receive_pack = false` also disables it under review.
    pub fn ssh_receive_pack_enabled(&self) -> bool {
        !self.storage_only() && self.ssh_receive_pack != Some(false)
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Eq)]
pub struct PushTokenConfig {
    pub name: String,
    pub token: String,
    /// Prefix authorization. Omitted or empty = whole repository.
    #[serde(default)]
    pub paths: Option<Vec<String>>,
}

fn default_git_anonymous_access() -> bool {
    true
}

impl Default for GitConfig {
    fn default() -> Self {
        Self {
            anonymous_access: default_git_anonymous_access(),
            push_auth: None,
            push_tokens: Vec::new(),
            ssh_receive_pack: None,
        }
    }
}

/// Component-boundary path authorization used by `[[git.push_tokens]].paths`.
/// `/foo` does not authorize `/foobar`.
pub fn token_path_authorizes(authorized: &str, pushed: &str) -> bool {
    let authorized = normalize_token_path(authorized);
    let pushed = normalize_token_path(pushed);
    if authorized == "/" {
        return true;
    }
    pushed == authorized || pushed.starts_with(&format!("{authorized}/"))
}

pub fn normalize_token_path(path: &str) -> String {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return "/".to_owned();
    }
    let mut p = trimmed.replace('\\', "/");
    if !p.starts_with('/') {
        p.insert(0, '/');
    }
    while p.len() > 1 && p.ends_with('/') {
        p.pop();
    }
    p
}

/// `[cedar]` authorization enforcement settings (ADR-UN-01).
#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct CedarConfig {
    /// Three-state enforcement switch: `off` | `shadow` | `enforce`.
    /// `off` = do not build or consume authorization data (default).
    #[serde(default = "default_cedar_enforcement")]
    pub enforcement: String,
}

impl Default for CedarConfig {
    fn default() -> Self {
        Self {
            enforcement: default_cedar_enforcement(),
        }
    }
}

fn default_cedar_enforcement() -> String {
    "off".to_string()
}

#[cfg(test)]
mod tests {
    use git_internal::hash::HashKind;

    use super::{LogConfig, MonoConfig, MonoObjectFormat};

    #[test]
    fn k8s_readiness_log_format_default_text() -> anyhow::Result<()> {
        let legacy: LogConfig = toml::from_str("level = 'info'\nprint_std = true")?;
        assert_eq!(legacy.format, "text");
        assert_eq!(LogConfig::default().format, "text");
        let structured: LogConfig =
            toml::from_str("level = 'info'\nprint_std = true\nformat = 'json'")?;
        assert_eq!(structured.format, "json");
        Ok(())
    }

    #[test]
    fn k8s_readiness_mst2_auth_token_redacted() {
        use crate::config::{
            Config,
            secret::SecretString,
            template::config_init_template,
            testing::{EnvVarGuard, env_lock},
        };
        let lock = env_lock();
        let _original = EnvVarGuard::remove(&lock, "MEGA_MST2__AUTH_TOKEN");
        let _enabled = EnvVarGuard::remove(&lock, "MEGA_MST2__ENABLED");
        let _identity = EnvVarGuard::remove(&lock, "MEGA_MST2__INSTANCE_UUID");
        let _publication = EnvVarGuard::remove(&lock, "MEGA_MST2__PUBLICATION_ENABLED");
        let _observation = EnvVarGuard::remove(&lock, "MEGA_MST2__PROJECTION_OBSERVATION_ENABLED");
        let root = tempfile::tempdir().unwrap();
        let file = "mst2-fixture-literal";
        let override_value = "mst2-fixture-override";
        let text = format!(
            "{}\n[mst2]\nenabled = true\ninstance_uuid = \"12345678-1234-4234-9234-123456789abc\"\nauth_token = \"{file}\"\n",
            config_init_template(root.path())
        );
        let check = |config: &Config, expected: &str| {
            let token: &SecretString = config.mst2.auth_token.as_ref().unwrap();
            assert!(token.expose_secret() == expected);
            for diagnostic in [
                format!("{:?}", config.mst2),
                format!("{config:?}"),
                toml::to_string(&config.mst2).unwrap(),
            ] {
                assert!(diagnostic.contains("***"));
                assert!(!diagnostic.contains(file) && !diagnostic.contains(override_value));
            }
            config.validate().unwrap();
        };
        check(&Config::load_str(&text).unwrap(), file);
        let _override = EnvVarGuard::set(&lock, "MEGA_MST2__AUTH_TOKEN", override_value);
        let mut config = Config::load_str(&text).unwrap();
        check(&config, override_value);
        config.mst2.auth_token = Some(SecretString::new(" \t "));
        assert!(
            config
                .validate()
                .unwrap_err()
                .to_string()
                .contains("mst2.auth_token")
        );
    }

    #[test]
    fn k8s_readiness_core_key_path_env_override() {
        use std::path::Path;

        use crate::{
            config::{
                Config,
                testing::{EnvVarGuard, env_lock},
            },
            contract::vault::integration::vault_core::VaultCore,
        };

        let lock = env_lock();
        let _clear = EnvVarGuard::remove(&lock, "MEGA_VAULT__CORE_KEY_PATH");
        let tmp = tempfile::tempdir().unwrap();
        let base = tmp.path().join("base.toml");
        let profile = tmp.path().join("profile.toml");
        let template = include_str!("../../config/config-review.toml");
        std::fs::write(&base, template).unwrap();
        let path = base.to_str().unwrap();
        let defaults = Config::load_vault_bootstrap(path).unwrap();
        assert_eq!(
            VaultCore::resolve_key_path(None),
            VaultCore::default_key_path()
        );
        assert_eq!(
            VaultCore::resolve_key_path(Some(&defaults.vault)),
            VaultCore::default_key_path()
        );
        std::fs::write(&profile, "[vault]\ncore_key_path = '/profile/key.json'\n").unwrap();
        let loaded = Config::load_vault_bootstrap_with_profile(path, Some(&profile)).unwrap();
        assert_eq!(
            VaultCore::resolve_key_path(Some(&loaded.vault)),
            Path::new("/profile/key.json")
        );
        let value = "/mounted/secret/core_key.json";
        let _env = EnvVarGuard::set(&lock, "MEGA_VAULT__CORE_KEY_PATH", value);
        let bootstrap = Config::load_vault_bootstrap_with_profile(path, Some(&profile)).unwrap();
        let full = Config::new_with_profile(path, Some(&profile)).unwrap();
        assert_eq!(
            bootstrap.vault.core_key_path.as_deref(),
            Some(Path::new(value))
        );
        assert_eq!(
            VaultCore::resolve_key_path(full.vault.as_ref()),
            Path::new(value)
        );
    }

    #[test]
    fn k8s_readiness_auto_migrate_defaults_true() {
        let config = super::DbConfig::default();
        assert!(config.auto_migrate);
        let mut values = toml::Table::try_from(config).unwrap();
        values.remove("auto_migrate");
        let legacy: super::DbConfig = values.clone().try_into().unwrap();
        assert!(legacy.auto_migrate);
        values.insert("auto_migrate".into(), false.into());
        let disabled: super::DbConfig = values.try_into().unwrap();
        assert!(!disabled.auto_migrate);
    }

    #[test]
    fn monorepo_object_format_defaults_and_accepts_sha_aliases() {
        let default_config: MonoConfig = toml::from_str(
            r#"
import_dir = "/third-party"
admin = ["admin"]
root_dirs = ["project"]
"#,
        )
        .expect("default object format should deserialize");
        assert_eq!(default_config.object_format, MonoObjectFormat::Sha1);

        for (value, expected) in [
            ("sha1", MonoObjectFormat::Sha1),
            ("sha-1", MonoObjectFormat::Sha1),
            ("sha256", MonoObjectFormat::Sha256),
            ("sha-256", MonoObjectFormat::Sha256),
            ("blake3", MonoObjectFormat::Blake3),
        ] {
            let config: MonoConfig = toml::from_str(&format!(
                r#"
import_dir = "/third-party"
admin = ["admin"]
root_dirs = ["project"]
object_format = "{value}"
"#
            ))
            .unwrap_or_else(|error| panic!("{value:?} should deserialize: {error}"));
            assert_eq!(config.object_format, expected);
        }

        let err = toml::from_str::<MonoConfig>(
            r#"
import_dir = "/third-party"
admin = ["admin"]
root_dirs = ["project"]
object_format = "black3"
"#,
        )
        .expect_err("the misspelled BLAKE3 value must not deserialize");
        assert!(err.to_string().contains("black3"));
    }

    #[test]
    fn b3_03_blake3_hash_kind_ok() {
        let config = MonoConfig {
            object_format: MonoObjectFormat::Blake3,
            ..Default::default()
        };
        assert_eq!(
            config.object_hash_kind().expect("blake3 maps to HashKind"),
            HashKind::Blake3
        );
    }

    #[test]
    fn b3_04_blake3_normal_service_ok() {
        for format in [MonoObjectFormat::Sha256, MonoObjectFormat::Blake3] {
            let config = MonoConfig {
                object_format: format,
                ..Default::default()
            };
            config
                .ensure_normal_service_object_format()
                .unwrap_or_else(|err| {
                    panic!("{format:?} must be servable for Libra/git-internal peers: {err}")
                });
        }
    }
}
