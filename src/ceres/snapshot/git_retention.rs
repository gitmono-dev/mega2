//! The bidirectional Git/MST2 retention boundary (spec 10 §7, issue #17).
//!
//! MST/2 must never delete a Git-owned raw blob on its own, and Git must not
//! prune a raw object MST/2 still needs. [`GitRetentionPort`] is the one
//! question both sides ask: does any snapshot, prepare, live lease, LIVE
//! retention node or active locator generation reference this object? The
//! answer is [`GitRetentionDecision::Keep`] unless the absence of every
//! reference is proven; an error is also "keep".
//!
//! Deleting goes through [`prune_shared_git_object`]: the port first fences
//! MST/2 (the object's retention identity becomes DELETING, which is
//! terminal), only then are the bytes deleted, and the claim is acknowledged
//! last. A crash in between leaves the fence in place, never a dangling read.
//! Without a wired port the `derived_and_shared_git` reclamation mode is
//! refused at startup and only MST/2-derived data is reclaimed.

use std::sync::Arc;

use crate::{
    ceres::snapshot::error::{SnapshotError, SnapshotErrorCode},
    common::errors::MegaError,
    config::{Mst2Config, Mst2ReclamationMode},
    orbit_api::{
        factory::MegaObjectStorageWrapper,
        object_storage::{ObjectKey, ObjectNamespace},
    },
};

/// What Git's GC plans to do with the object.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GitGcAction {
    /// Remove the object's bytes from shared storage.
    Prune,
}

/// One reason the object must stay.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KeepReason {
    /// A metadata prepare is in flight; its pages may name the object.
    PrepareInFlight,
    /// An unexpired durable lease pins a fixed view MST/2 knows the object in.
    ActiveLease,
    /// The object's retention identity is LIVE and still has a root or an
    /// incoming edge.
    ReachableRetentionNode,
    /// A PENDING or VERIFIED storage locator generation points at it.
    ActiveLocatorGeneration,
    /// An open locator compaction still names it as a location.
    LocatorCompaction,
    /// MST/2 already claimed the object for its own removal.
    RetentionClaimPending,
    /// The check itself failed; an unknown answer keeps the object.
    Unknown(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GitRetentionDecision {
    Keep(Vec<KeepReason>),
    /// No MST/2 reference exists at the time of the check.
    Clear,
}

/// The result of asking for a fenced deletion.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GitDeletionClaim {
    Keep(Vec<KeepReason>),
    /// MST/2 can no longer acquire the object; delete it, then `complete`.
    Claimed {
        operation_id: String,
    },
}

#[async_trait::async_trait]
pub trait GitRetentionPort: Send + Sync {
    /// Read-only answer for a planned action on `object_id` (a Git oid).
    async fn check(
        &self,
        object_id: &str,
        action: GitGcAction,
    ) -> Result<GitRetentionDecision, SnapshotError>;

    /// Re-check under the retention lock and, when clear, fence MST/2 off
    /// the object until the deletion is acknowledged.
    async fn claim_deletion(
        &self,
        object_id: &str,
        action: GitGcAction,
    ) -> Result<GitDeletionClaim, SnapshotError>;

    /// Acknowledge that the claimed bytes are gone. Idempotent.
    async fn complete_deletion(&self, operation_id: &str) -> Result<(), SnapshotError>;
}

/// Ask the port; a failed check is a keep, never a delete.
pub async fn decide(
    port: &dyn GitRetentionPort,
    object_id: &str,
    action: GitGcAction,
) -> GitRetentionDecision {
    match port.check(object_id, action).await {
        Ok(decision) => decision,
        Err(error) => {
            tracing::warn!(object_id, %error, "Git retention check failed; keeping the object");
            GitRetentionDecision::Keep(vec![KeepReason::Unknown(error.to_string())])
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GitPruneOutcome {
    Kept(Vec<KeepReason>),
    Pruned,
}

/// The only path that may delete a shared Git raw blob. It requires the
/// `derived_and_shared_git` mode and a port that proves the object clear.
pub async fn prune_shared_git_object(
    config: &Mst2Config,
    port: &dyn GitRetentionPort,
    objects: &MegaObjectStorageWrapper,
    object_id: &str,
) -> Result<GitPruneOutcome, SnapshotError> {
    if config.reclamation_mode != Mst2ReclamationMode::DerivedAndSharedGit {
        return Ok(GitPruneOutcome::Kept(vec![KeepReason::Unknown(
            "mst2.reclamation_mode keeps shared Git raw blobs".into(),
        )]));
    }
    let operation_id = match port.claim_deletion(object_id, GitGcAction::Prune).await? {
        GitDeletionClaim::Keep(reasons) => return Ok(GitPruneOutcome::Kept(reasons)),
        GitDeletionClaim::Claimed { operation_id } => operation_id,
    };
    // The fence is durable: a failure here leaves the claim PENDING and the
    // object unreachable for MST/2 until a retry deletes and completes it.
    objects
        .inner
        .delete(&ObjectKey {
            namespace: ObjectNamespace::Git,
            key: object_id.to_owned(),
        })
        .await
        .map_err(|error| {
            SnapshotError::new(
                SnapshotErrorCode::TemporaryUnavailable,
                format!("shared Git raw blob deletion failed: {error}"),
            )
        })?;
    port.complete_deletion(&operation_id).await?;
    Ok(GitPruneOutcome::Pruned)
}

/// Startup refusal (not a warning): the stronger mode needs the port.
pub fn check_reclamation_startup(
    config: &Mst2Config,
    port: Option<&Arc<dyn GitRetentionPort>>,
) -> Result<(), MegaError> {
    if config.reclamation_mode == Mst2ReclamationMode::DerivedAndSharedGit && port.is_none() {
        return Err(MegaError::Other(
            "mst2.reclamation_mode = \"derived_and_shared_git\" requires a wired GitRetentionPort \
             (PostgreSQL storage); refusing to start. Use \"derived_only\" or wire the port."
                .into(),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    struct AlwaysClear;

    #[async_trait::async_trait]
    impl GitRetentionPort for AlwaysClear {
        async fn check(
            &self,
            _object_id: &str,
            _action: GitGcAction,
        ) -> Result<GitRetentionDecision, SnapshotError> {
            Ok(GitRetentionDecision::Clear)
        }
        async fn claim_deletion(
            &self,
            _object_id: &str,
            _action: GitGcAction,
        ) -> Result<GitDeletionClaim, SnapshotError> {
            Ok(GitDeletionClaim::Claimed {
                operation_id: "op".into(),
            })
        }
        async fn complete_deletion(&self, _operation_id: &str) -> Result<(), SnapshotError> {
            Ok(())
        }
    }

    #[test]
    fn shared_git_mode_is_refused_at_startup_without_a_port() {
        let mut config = Mst2Config::default();
        assert_eq!(config.reclamation_mode, Mst2ReclamationMode::DerivedOnly);
        check_reclamation_startup(&config, None).expect("derived-only needs no port");
        config.reclamation_mode = Mst2ReclamationMode::DerivedAndSharedGit;
        let error = check_reclamation_startup(&config, None)
            .expect_err("the stronger mode must not start without the port");
        assert!(error.to_string().contains("GitRetentionPort"), "{error}");
        let port: Arc<dyn GitRetentionPort> = Arc::new(AlwaysClear);
        check_reclamation_startup(&config, Some(&port)).expect("a wired port allows it");
    }

    #[test]
    fn reclamation_mode_parses_from_toml_and_defaults_to_derived_only() {
        let config: Mst2Config = toml::from_str("").unwrap();
        assert_eq!(config.reclamation_mode, Mst2ReclamationMode::DerivedOnly);
        assert_eq!(config.max_retention_bytes, None);
        let config: Mst2Config = toml::from_str(
            "reclamation_mode = \"derived_and_shared_git\"\nmax_retention_bytes = 4096",
        )
        .unwrap();
        assert_eq!(
            config.reclamation_mode,
            Mst2ReclamationMode::DerivedAndSharedGit
        );
        assert_eq!(config.max_retention_bytes, Some(4096));
        assert!(toml::from_str::<Mst2Config>("reclamation_mode = \"everything\"").is_err());
    }

    #[tokio::test]
    async fn derived_only_mode_never_prunes_even_a_clear_object() {
        let git = crate::jupiter::service::git_service::GitService::mock();
        let oid = git
            .save_object_from_raw(b"kept".to_vec().into())
            .await
            .unwrap();
        let outcome =
            prune_shared_git_object(&Mst2Config::default(), &AlwaysClear, &git.obj_storage, &oid)
                .await
                .unwrap();
        assert!(matches!(outcome, GitPruneOutcome::Kept(_)));
        assert!(
            git.obj_storage
                .inner
                .get_stream(&ObjectKey {
                    namespace: ObjectNamespace::Git,
                    key: oid,
                })
                .await
                .is_ok(),
            "NoopReaper safety: the raw blob is untouched"
        );
    }
}
