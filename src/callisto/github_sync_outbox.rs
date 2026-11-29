//! `SeaORM` Entity and creation-time binding identity snapshot for the
//! transactional GitHub sync outbox (`github_sync_outbox`, plan-20260920 /
//! `OX-67`, `OX-68`).

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::{
    common::errors::MegaError,
    config::{GithubSyncBinding, GithubSyncConfig},
};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "github_sync_outbox")]
pub struct Model {
    /// Stable monotonic row id allocated inside the `MONO_WRITE_LOCK`-serialized
    /// B3 transaction (`OX-67`).
    #[sea_orm(primary_key)]
    pub row_id: i64,
    pub queue_id: i64,
    #[sea_orm(column_type = "Text")]
    pub binding_id: String,
    /// Opaque serialized event payload (byte-for-byte roundtrip preserved).
    #[sea_orm(column_type = "VarBinary(StringLen::None)")]
    pub payload: Vec<u8>,
    pub completed_at: Option<DateTimeWithTimeZone>,
    pub created_at: DateTimeWithTimeZone,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}

/// Schema version for serialized `github_sync_outbox.payload` bytes.
pub const OUTBOX_PAYLOAD_SCHEMA_VERSION: u32 = 1;

/// Compute the deterministic creation-time config identity for a binding
/// (`OX-68`, `OX-74`). Any change to the binding target or SSH transport
/// identity changes this digest.
pub fn compute_binding_config_identity(
    config: &GithubSyncConfig,
    binding: &GithubSyncBinding,
) -> String {
    let mut hasher = Sha256::new();
    for field in [
        binding.id.as_str(),
        binding.path.as_str(),
        binding.remote.as_str(),
        config.ssh_host.as_str(),
        config.ssh_user.as_str(),
        config.ssh_host_key.as_str(),
        config.ssh_key_ref.as_str(),
    ] {
        let len = (field.len() as u64).to_be_bytes();
        hasher.update(len);
        hasher.update(field.as_bytes());
    }
    hex::encode(hasher.finalize())
}

/// Creation-time immutable binding identity snapshot stored inside an outbox
/// row (`OX-68`). Restart/retry consumers read only this persisted snapshot
/// rather than recomputing identity from reloaded live config.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct BindingIdentitySnapshot {
    pub schema_version: u32,
    pub binding_id: String,
    pub path: String,
    pub remote: String,
    pub config_identity: String,
}

impl BindingIdentitySnapshot {
    /// Capture the exact creation-time binding path, remote, and config identity.
    pub fn capture(config: &GithubSyncConfig, binding: &GithubSyncBinding) -> Self {
        Self {
            schema_version: OUTBOX_PAYLOAD_SCHEMA_VERSION,
            binding_id: binding.id.clone(),
            path: binding.path.clone(),
            remote: binding.remote.clone(),
            config_identity: compute_binding_config_identity(config, binding),
        }
    }

    /// Construct from explicit frozen identity fields (e.g. tests or replay).
    pub fn from_frozen(
        binding_id: impl Into<String>,
        path: impl Into<String>,
        remote: impl Into<String>,
        config_identity: impl Into<String>,
    ) -> Self {
        Self {
            schema_version: OUTBOX_PAYLOAD_SCHEMA_VERSION,
            binding_id: binding_id.into(),
            path: path.into(),
            remote: remote.into(),
            config_identity: config_identity.into(),
        }
    }

    /// Serialize this identity snapshot into canonical opaque bytes for `payload`.
    pub fn to_payload_bytes(&self) -> Result<Vec<u8>, MegaError> {
        serde_json::to_vec(self).map_err(|e| {
            MegaError::Other(format!(
                "failed to serialize github_sync_outbox identity snapshot: {e}"
            ))
        })
    }

    /// Restore the creation-time identity snapshot from persisted `payload` bytes
    /// without consulting current runtime configuration.
    pub fn from_payload_bytes(bytes: &[u8]) -> Result<Self, MegaError> {
        let snap: Self = serde_json::from_slice(bytes).map_err(|e| {
            MegaError::Other(format!(
                "failed to decode github_sync_outbox identity snapshot: {e}"
            ))
        })?;
        if snap.schema_version != OUTBOX_PAYLOAD_SCHEMA_VERSION {
            return Err(MegaError::Other(format!(
                "unsupported github_sync_outbox payload schema_version {}",
                snap.schema_version
            )));
        }
        Ok(snap)
    }

    /// Restore the creation-time identity snapshot from a persisted DB row.
    pub fn from_model(model: &Model) -> Result<Self, MegaError> {
        let snap = Self::from_payload_bytes(&model.payload)?;
        if snap.binding_id != model.binding_id {
            return Err(MegaError::Other(format!(
                "github_sync_outbox row {} binding_id mismatch: column '{}' vs payload '{}'",
                model.row_id, model.binding_id, snap.binding_id
            )));
        }
        Ok(snap)
    }
}

/// Closed set of B3 change-set event kinds persisted in `github_sync_outbox`
/// (`OX-182`, `github-sync.md` Q1).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OutboxEventKind {
    Upsert,
    Advance,
    Delete,
}

impl OutboxEventKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Upsert => "upsert",
            Self::Advance => "advance",
            Self::Delete => "delete",
        }
    }
}

/// Typed unvalidated outbox row candidate combining the creation-time binding
/// identity snapshot (`OX-68`) with `old_oid`, `new_oid`, and closed
/// [`OutboxEventKind`] (`OX-182`). Must pass `OX-229` hash-kind and zero-OID
/// boundary validation before SQL persistence (`OX-11`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct OutboxRowCandidate {
    #[serde(flatten)]
    pub identity: BindingIdentitySnapshot,
    pub old_oid: String,
    pub new_oid: String,
    pub kind: OutboxEventKind,
}

impl OutboxRowCandidate {
    pub fn new(
        identity: BindingIdentitySnapshot,
        old_oid: impl Into<String>,
        new_oid: impl Into<String>,
        kind: OutboxEventKind,
    ) -> Self {
        Self {
            identity,
            old_oid: old_oid.into(),
            new_oid: new_oid.into(),
            kind,
        }
    }

    pub fn to_payload_bytes(&self) -> Result<Vec<u8>, MegaError> {
        serde_json::to_vec(self).map_err(|e| {
            MegaError::Other(format!(
                "failed to serialize github_sync_outbox candidate payload: {e}"
            ))
        })
    }

    pub fn from_payload_bytes(bytes: &[u8]) -> Result<Self, MegaError> {
        let candidate: Self = serde_json::from_slice(bytes).map_err(|e| {
            MegaError::Other(format!(
                "failed to decode github_sync_outbox candidate payload: {e}"
            ))
        })?;
        if candidate.identity.schema_version != OUTBOX_PAYLOAD_SCHEMA_VERSION {
            return Err(MegaError::Other(format!(
                "unsupported github_sync_outbox payload schema_version {}",
                candidate.identity.schema_version
            )));
        }
        Ok(candidate)
    }

    pub fn from_model(model: &Model) -> Result<Self, MegaError> {
        let candidate = Self::from_payload_bytes(&model.payload)?;
        if candidate.identity.binding_id != model.binding_id {
            return Err(MegaError::Other(format!(
                "github_sync_outbox row {} binding_id mismatch: column '{}' vs payload '{}'",
                model.row_id, model.binding_id, candidate.identity.binding_id
            )));
        }
        Ok(candidate)
    }
}

#[cfg(test)]
mod tests {
    use chrono::Utc;

    use super::*;

    fn sample_config(
        path: &str,
        remote: &str,
        ssh_host: &str,
    ) -> (GithubSyncConfig, GithubSyncBinding) {
        let binding = GithubSyncBinding {
            id: "bind-alpha".to_string(),
            path: path.to_string(),
            remote: remote.to_string(),
        };
        let cfg = GithubSyncConfig {
            enabled: true,
            ssh_host: ssh_host.to_string(),
            ssh_user: "git".to_string(),
            ssh_host_key:
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    .to_string(),
            ssh_key_ref: "vault://github_sync/deploy-key".to_string(),
            bindings: vec![binding.clone()],
            ..GithubSyncConfig::default()
        };
        (cfg, binding)
    }

    #[test]
    fn binding_identity_snapshot_fields() {
        let (cfg, binding) = sample_config("/projects/alpha", "org/alpha", "ssh.github.com:443");
        let expected_id = compute_binding_config_identity(&cfg, &binding);

        let snap = BindingIdentitySnapshot::capture(&cfg, &binding);
        assert_eq!(snap.schema_version, OUTBOX_PAYLOAD_SCHEMA_VERSION);
        assert_eq!(snap.binding_id, "bind-alpha");
        assert_eq!(snap.path, "/projects/alpha");
        assert_eq!(snap.remote, "org/alpha");
        assert_eq!(snap.config_identity, expected_id);
        assert_eq!(snap.config_identity.len(), 64);

        // Changing any transport/binding field changes config_identity deterministically.
        let (cfg_diff_host, b_same) =
            sample_config("/projects/alpha", "org/alpha", "github.com:22");
        assert_ne!(
            compute_binding_config_identity(&cfg_diff_host, &b_same),
            expected_id
        );
    }

    #[test]
    fn row_identity_survives_config_reload() {
        let (orig_cfg, orig_binding) =
            sample_config("/projects/alpha", "org/alpha-orig", "ssh.github.com:443");
        let created = BindingIdentitySnapshot::capture(&orig_cfg, &orig_binding);
        let payload = created.to_payload_bytes().expect("serialize snapshot");

        let persisted_row = Model {
            row_id: 42,
            queue_id: 1001,
            binding_id: orig_binding.id.clone(),
            payload,
            completed_at: None,
            created_at: Utc::now().into(),
        };

        // Simulate restart/reload with mutated binding path, remote, and ssh_host.
        let (reloaded_cfg, reloaded_binding) =
            sample_config("/projects/alpha-renamed", "org/alpha-new", "github.com:22");
        let reloaded_snap = BindingIdentitySnapshot::capture(&reloaded_cfg, &reloaded_binding);
        assert_ne!(reloaded_snap.path, created.path);
        assert_ne!(reloaded_snap.remote, created.remote);
        assert_ne!(reloaded_snap.config_identity, created.config_identity);

        // Recovery from persisted row uses only stored snapshot, never reloaded live config.
        let restored = BindingIdentitySnapshot::from_model(&persisted_row).expect("restore row");
        assert_eq!(restored, created);
        assert_eq!(restored.path, "/projects/alpha");
        assert_eq!(restored.remote, "org/alpha-orig");
        assert_eq!(restored.config_identity, created.config_identity);
    }

    #[test]
    fn row_oid_and_kind_candidate() {
        let (cfg, binding) = sample_config("/projects/alpha", "org/alpha", "ssh.github.com:443");
        let snap = BindingIdentitySnapshot::capture(&cfg, &binding);

        let old_oid = "1".repeat(40);
        let new_oid = "2".repeat(40);
        for (kind, expected_wire) in [
            (OutboxEventKind::Upsert, "upsert"),
            (OutboxEventKind::Advance, "advance"),
            (OutboxEventKind::Delete, "delete"),
        ] {
            let candidate =
                OutboxRowCandidate::new(snap.clone(), old_oid.clone(), new_oid.clone(), kind);
            assert_eq!(candidate.identity, snap);
            assert_eq!(candidate.old_oid, old_oid);
            assert_eq!(candidate.new_oid, new_oid);
            assert_eq!(candidate.kind, kind);
            assert_eq!(candidate.kind.as_str(), expected_wire);

            let bytes = candidate.to_payload_bytes().expect("serialize candidate");
            let restored =
                OutboxRowCandidate::from_payload_bytes(&bytes).expect("decode candidate");
            assert_eq!(restored, candidate);

            // OX-68 identity snapshot extraction remains compatible with full candidate bytes.
            let id_only =
                BindingIdentitySnapshot::from_payload_bytes(&bytes).expect("decode identity only");
            assert_eq!(id_only, snap);
        }

        // Closed enum rejects unknown event kinds on deserialization.
        let unknown_kind_json = serde_json::json!({
            "schema_version": OUTBOX_PAYLOAD_SCHEMA_VERSION,
            "binding_id": "bind-alpha",
            "path": "/projects/alpha",
            "remote": "org/alpha",
            "config_identity": snap.config_identity,
            "old_oid": old_oid,
            "new_oid": new_oid,
            "kind": "force_push",
        });
        let err = OutboxRowCandidate::from_payload_bytes(
            &serde_json::to_vec(&unknown_kind_json).unwrap(),
        )
        .expect_err("unknown kind must be rejected");
        assert!(err.to_string().contains("decode github_sync_outbox"));
    }
}
