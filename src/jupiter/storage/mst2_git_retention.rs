//! PostgreSQL `GitRetentionPort` (spec 10 §7, issue #17).
//!
//! A Git raw object is referenced by MST/2 when any of these hold:
//! * a metadata prepare is PREPARING (its pages may name any object);
//! * MST/2 knows the object (verified fact, chunk-map source, locator or
//!   retention identity) and an unexpired durable lease exists;
//! * its retention identity `object:git:<oid>` is LIVE with a root or an
//!   incoming edge;
//! * a PENDING or VERIFIED locator generation, or an open compaction, names it.
//!
//! The claim runs the same checks under the retention lock and then marks the
//! identity DELETING with a PENDING `git-gc:` operation. DELETING is terminal,
//! so no prepare, lease or edge can acquire the object while Git deletes it.

use sea_orm::{ConnectionTrait, DatabaseConnection, DatabaseTransaction, TransactionTrait};

use super::mst2_retention::{
    GcClaim, PostgresRetentionRepository, finish, internal, statement, unavailable,
};
use crate::ceres::snapshot::{
    error::SnapshotError,
    git_retention::{
        GitDeletionClaim, GitGcAction, GitRetentionDecision, GitRetentionPort, KeepReason,
    },
};

/// Retention identity of a shared Git raw object.
pub fn git_object_node_id(oid: &str) -> String {
    format!("object:git:{oid}")
}

const GIT_GC_PREFIX: &str = "git-gc:";

const REFERENCES: &str = "
WITH known AS (
  SELECT EXISTS(SELECT 1 FROM mst2_chunk_map_source WHERE git_oid = $1)
      OR EXISTS(SELECT 1 FROM mst2_verified_object WHERE git_oid = $1)
      OR EXISTS(SELECT 1 FROM mst2_storage_locator WHERE storage_domain = 'git' AND key = $1)
      OR EXISTS(SELECT 1 FROM mst2_retention_node WHERE node_id = $2) AS known
)
SELECT
  EXISTS(SELECT 1 FROM mst2_metadata_prepare WHERE state = 'PREPARING') AS prepare,
  (SELECT known FROM known) AND EXISTS(SELECT 1 FROM mst2_snapshot_lease
    WHERE state = 'ACTIVE' AND expires_at_unix >= extract(epoch FROM clock_timestamp())::bigint) AS lease,
  EXISTS(SELECT 1 FROM mst2_retention_node n WHERE n.node_id = $2 AND n.state = 'LIVE'
    AND (EXISTS(SELECT 1 FROM mst2_retention_root r WHERE r.node_id = n.node_id)
      OR EXISTS(SELECT 1 FROM mst2_retention_edge e WHERE e.child_id = n.node_id))) AS reachable,
  EXISTS(SELECT 1 FROM mst2_storage_locator WHERE storage_domain = 'git' AND key = $1
    AND state IN ('PENDING','VERIFIED')) AS locator,
  EXISTS(SELECT 1 FROM mst2_locator_compaction WHERE (old_key = $1 OR new_key = $1)
    AND state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED')) AS compaction,
  EXISTS(SELECT 1 FROM mst2_retention_node WHERE node_id = $2 AND state = 'DELETING') AS claimed
";

#[derive(Clone)]
pub struct PostgresGitRetentionPort {
    connection: DatabaseConnection,
}

impl PostgresGitRetentionPort {
    pub fn new(connection: DatabaseConnection) -> Self {
        Self { connection }
    }

    async fn reasons<C: ConnectionTrait>(
        connection: &C,
        oid: &str,
    ) -> Result<Vec<KeepReason>, SnapshotError> {
        validate_oid(oid)?;
        let row = connection
            .query_one_raw(statement(
                REFERENCES,
                [oid.into(), git_object_node_id(oid).into()],
            ))
            .await
            .map_err(internal)?
            .ok_or_else(|| internal("Git retention check returned no row"))?;
        let mut reasons = Vec::new();
        for (column, reason) in [
            ("prepare", KeepReason::PrepareInFlight),
            ("lease", KeepReason::ActiveLease),
            ("reachable", KeepReason::ReachableRetentionNode),
            ("locator", KeepReason::ActiveLocatorGeneration),
            ("compaction", KeepReason::LocatorCompaction),
            ("claimed", KeepReason::RetentionClaimPending),
        ] {
            if row.try_get::<bool>("", column).map_err(internal)? {
                reasons.push(reason);
            }
        }
        Ok(reasons)
    }

    async fn claim_in_txn(
        txn: &DatabaseTransaction,
        oid: &str,
    ) -> Result<GitDeletionClaim, SnapshotError> {
        // The retention lock orders this claim against every acquisition.
        let locked = super::mst2_retention::begin_graph(txn).await?;
        let result = async {
            let reasons = Self::reasons(&locked, oid).await?;
            if !reasons.is_empty() {
                return Ok(GitDeletionClaim::Keep(reasons));
            }
            let node = git_object_node_id(oid);
            PostgresRetentionRepository::readmit_removed_in_txn(&locked, &node).await?;
            locked
                .execute_raw(statement(
                    "INSERT INTO mst2_retention_node (node_id, kind, state, bytes, incoming_refs, created_at) \
                     VALUES ($1, 'verified_object', 'LIVE', 0, 0, now()) ON CONFLICT (node_id) DO NOTHING",
                    [node.clone().into()],
                ))
                .await
                .map_err(internal)?;
            let operation_id = format!("{GIT_GC_PREFIX}{}", uuid::Uuid::new_v4());
            match PostgresRetentionRepository::mark_deleting_in_txn(&locked, &operation_id, &node)
                .await?
            {
                GcClaim::Marked => Ok(GitDeletionClaim::Claimed { operation_id }),
                _ => Ok(GitDeletionClaim::Keep(vec![KeepReason::ReachableRetentionNode])),
            }
        }
        .await;
        finish(locked, result).await
    }
}

fn validate_oid(oid: &str) -> Result<(), SnapshotError> {
    if !matches!(oid.len(), 40 | 64)
        || !oid
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(unavailable(
            "Git retention checks need a lowercase hex object id",
        ));
    }
    Ok(())
}

#[async_trait::async_trait]
impl GitRetentionPort for PostgresGitRetentionPort {
    async fn check(
        &self,
        object_id: &str,
        _action: GitGcAction,
    ) -> Result<GitRetentionDecision, SnapshotError> {
        let reasons = Self::reasons(&self.connection, object_id).await?;
        Ok(if reasons.is_empty() {
            GitRetentionDecision::Clear
        } else {
            GitRetentionDecision::Keep(reasons)
        })
    }

    async fn claim_deletion(
        &self,
        object_id: &str,
        _action: GitGcAction,
    ) -> Result<GitDeletionClaim, SnapshotError> {
        validate_oid(object_id)?;
        let txn = self.connection.begin().await.map_err(internal)?;
        let result = Self::claim_in_txn(&txn, object_id).await;
        finish(txn, result).await
    }

    async fn complete_deletion(&self, operation_id: &str) -> Result<(), SnapshotError> {
        if !operation_id.starts_with(GIT_GC_PREFIX) {
            return Err(unavailable("not a Git deletion claim"));
        }
        PostgresRetentionRepository::new(self.connection.clone())
            .complete_gc(operation_id)
            .await
            .map(|_| ())
    }
}

#[cfg(test)]
#[path = "mst2_git_retention_tests.rs"]
mod tests;
