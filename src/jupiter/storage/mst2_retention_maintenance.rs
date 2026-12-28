//! Durable GC replay and the full-graph mark audit (issue #16, spec 10 §6).
//!
//! * [`RetentionGcReplayer`] finishes PENDING removals that the coordinator
//!   store claimed but never completed, e.g. after a crash between
//!   `mark_deleting` and `remove`. It repeats the idempotent physical reap
//!   and then `complete_gc`, whose edges, counters, log rows and APPLIED
//!   receipt commit together. A second replay finds APPLIED and does nothing.
//!   Under a non-physical reaper (the default `NoopReaper`) DELETING nodes
//!   keep protecting their children, exactly like the in-memory store, so the
//!   replayer leaves them PENDING.
//! * [`audit_marks`] compares the stored counters and states with the edge and
//!   root rows and the root-reachable set, in one consistent snapshot. Any
//!   mismatch latches `mst2_retention_reclaim_halt`: no GC claim or removal
//!   commits until an operator repairs the graph and a later clean audit
//!   clears the latch through [`clear_reclamation_halt`].

use std::{
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use sea_orm::{AccessMode, ConnectionTrait, IsolationLevel, TransactionTrait};
use serde::Serialize;
use serde_json::json;
use tokio_util::sync::CancellationToken;

use super::{
    mst2_retention::{PostgresRetentionRepository, finish, internal, statement, unavailable},
    mst2_retention_store::{COORDINATOR_GC_PREFIX, model_node},
};
use crate::ceres::snapshot::{
    error::SnapshotError,
    retention::{NodeState, Reaper},
};

/// Bounded sample of offending node ids kept per mismatch kind.
const SAMPLE: i64 = 32;

static AUDIT_FAILURES: AtomicU64 = AtomicU64::new(0);

/// Process-wide count of failed mark audits (diagnostic metric).
pub fn mark_audit_failures() -> u64 {
    AUDIT_FAILURES.load(Ordering::Relaxed)
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ReplayReport {
    /// Nodes whose removal this pass completed.
    pub completed: Vec<String>,
    /// Operations another worker had already applied.
    pub already_applied: usize,
    /// PENDING operations left alone because the reaper is not physical.
    pub deferred: usize,
    /// Reclamation is latched off by a failed mark audit.
    pub halted: bool,
}

pub struct RetentionGcReplayer {
    repository: PostgresRetentionRepository,
    reaper: Arc<dyn Reaper>,
}

impl RetentionGcReplayer {
    pub fn new(repository: PostgresRetentionRepository, reaper: Arc<dyn Reaper>) -> Self {
        Self { repository, reaper }
    }

    pub async fn replay_pending(&self, limit: u64) -> Result<ReplayReport, SnapshotError> {
        let mut report = ReplayReport::default();
        if let Some(reason) = self.repository.reclamation_halt().await? {
            tracing::warn!(%reason, "MST/2 retention replay skipped: reclamation is halted");
            report.halted = true;
            return Ok(report);
        }
        for op in self
            .repository
            .pending_gc_owned(COORDINATOR_GC_PREFIX, limit)
            .await?
        {
            if !self.reaper.physical() {
                report.deferred += 1;
                continue;
            }
            let Some(model) = self.repository.node(&op.node_id).await? else {
                // `complete_gc` reports the integrity failure for a lost node.
                self.repository.complete_gc(&op.operation_id).await?;
                continue;
            };
            let node = model_node(model)?;
            if node.state != NodeState::Deleting {
                return Err(unavailable("pending GC node is not DELETING"));
            }
            // Repeat the idempotent physical delete: the crash may have hit
            // before or after it. Only then acknowledge the removal.
            let reaper = self.reaper.clone();
            let reaped = node.clone();
            tokio::task::spawn_blocking(move || reaper.reap(&reaped))
                .await
                .map_err(internal)??;
            let completion = self.repository.complete_gc(&op.operation_id).await?;
            if completion.replayed {
                report.already_applied += 1;
            } else {
                report.completed.push(node.id);
            }
        }
        Ok(report)
    }

    /// Periodic replay plus mark audit until `token` is cancelled.
    pub fn spawn(
        self,
        interval: Duration,
        token: CancellationToken,
    ) -> tokio::task::JoinHandle<()> {
        tokio::spawn(async move {
            let mut ticks = tokio::time::interval(interval);
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tokio::select! {
                    _ = token.cancelled() => break,
                    _ = ticks.tick() => {
                        tokio::select! {
                            _ = token.cancelled() => break,
                            result = self.tick() => if let Err(error) = result {
                                tracing::warn!(%error, "MST/2 retention maintenance tick failed");
                            }
                        }
                    }
                }
            }
        })
    }

    async fn tick(&self) -> Result<(), SnapshotError> {
        let audit = audit_marks(&self.repository).await?;
        if audit.clean() {
            self.replay_pending(64).await?;
        }
        Ok(())
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct MarkMismatch {
    pub kind: &'static str,
    pub count: i64,
    pub sample: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct MarkAuditReport {
    pub run_id: i64,
    pub live_nodes: i64,
    pub reachable_nodes: i64,
    pub mismatches: Vec<MarkMismatch>,
}

impl MarkAuditReport {
    pub fn clean(&self) -> bool {
        self.mismatches.is_empty()
    }
}

/// Each check selects offending node ids. Together they cover counters,
/// terminal DELETING state and the claim log.
const CHECKS: [(&str, &str); 6] = [
    (
        "incoming_ref_count",
        "SELECT n.node_id FROM mst2_retention_node n \
         WHERE n.incoming_refs <> (SELECT count(*) FROM mst2_retention_edge e WHERE e.child_id = n.node_id)",
    ),
    (
        "deleting_with_root",
        "SELECT DISTINCT n.node_id FROM mst2_retention_node n \
         JOIN mst2_retention_root r ON r.node_id = n.node_id WHERE n.state = 'DELETING'",
    ),
    (
        "deleting_with_incoming_edge",
        "SELECT DISTINCT n.node_id FROM mst2_retention_node n \
         JOIN mst2_retention_edge e ON e.child_id = n.node_id WHERE n.state = 'DELETING'",
    ),
    (
        "deleting_without_pending_operation",
        "SELECT n.node_id FROM mst2_retention_node n WHERE n.state = 'DELETING' \
         AND NOT EXISTS (SELECT 1 FROM mst2_retention_gc_op op \
           WHERE op.node_id = n.node_id AND op.state = 'PENDING')",
    ),
    (
        "pending_operation_without_deleting_node",
        "SELECT op.node_id FROM mst2_retention_gc_op op WHERE op.state = 'PENDING' \
         AND NOT EXISTS (SELECT 1 FROM mst2_retention_node n \
           WHERE n.node_id = op.node_id AND n.state = 'DELETING')",
    ),
    (
        "removed_identity_resurrected",
        "SELECT n.node_id FROM mst2_retention_node n JOIN mst2_retention_gc_op op \
           ON op.node_id = n.node_id AND op.state = 'APPLIED' \
         WHERE NOT EXISTS (SELECT 1 FROM mst2_retention_gc_log l \
           WHERE l.operation_id = op.operation_id AND l.step = 'rebuild')",
    ),
];

/// Run one mark audit and record it. Reads use a single REPEATABLE READ
/// snapshot: every graph mutation commits atomically, so a mismatch seen
/// there is real, and the audit never blocks writers on the graph lock.
pub async fn audit_marks(
    repository: &PostgresRetentionRepository,
) -> Result<MarkAuditReport, SnapshotError> {
    let connection = repository.connection();
    let snapshot = connection
        .begin_with_config(
            Some(IsolationLevel::RepeatableRead),
            Some(AccessMode::ReadOnly),
        )
        .await
        .map_err(internal)?;
    let mut report = MarkAuditReport::default();
    let mut started = String::new();
    let read = async {
        started = snapshot
            .query_one_raw(statement("SELECT clock_timestamp()::text AS started", []))
            .await
            .map_err(internal)?
            .ok_or_else(|| internal("audit clock returned no row"))?
            .try_get("", "started")
            .map_err(internal)?;
        for (kind, query) in CHECKS {
            let row = snapshot
                .query_one_raw(statement(
                    &format!(
                        "WITH bad AS ({query}) SELECT count(*) AS n, \
                         coalesce((SELECT jsonb_agg(node_id ORDER BY node_id) FROM \
                           (SELECT node_id FROM bad ORDER BY node_id LIMIT $1) s), '[]'::jsonb)::text AS sample \
                         FROM bad"
                    ),
                    [SAMPLE.into()],
                ))
                .await
                .map_err(internal)?
                .ok_or_else(|| internal("audit check returned no row"))?;
            let count: i64 = row.try_get("", "n").map_err(internal)?;
            if count > 0 {
                let sample: String = row.try_get("", "sample").map_err(internal)?;
                report.mismatches.push(MarkMismatch {
                    kind,
                    count,
                    sample: serde_json::from_str(&sample).map_err(internal)?,
                });
            }
        }
        let totals = snapshot
            .query_one_raw(statement(
                "WITH RECURSIVE reach(node_id) AS ( \
                   SELECT DISTINCT node_id FROM mst2_retention_root \
                   UNION SELECT e.child_id FROM reach JOIN mst2_retention_edge e ON e.parent_id = reach.node_id) \
                 SELECT (SELECT count(*) FROM mst2_retention_node WHERE state = 'LIVE') AS live, \
                        (SELECT count(*) FROM reach) AS reachable",
                [],
            ))
            .await
            .map_err(internal)?
            .ok_or_else(|| internal("audit totals returned no row"))?;
        report.live_nodes = totals.try_get("", "live").map_err(internal)?;
        report.reachable_nodes = totals.try_get("", "reachable").map_err(internal)?;
        Ok(())
    }
    .await;
    finish(snapshot, read).await?;

    let mismatch_count: i64 = report.mismatches.iter().map(|m| m.count).sum();
    let outcome = if report.clean() { "CLEAN" } else { "MISMATCH" };
    let txn = connection.begin().await.map_err(internal)?;
    let write = async {
        let row = txn
            .query_one_raw(statement(
                "INSERT INTO mst2_retention_audit \
                 (started_at, outcome, live_nodes, reachable_nodes, mismatch_count, report) \
                 VALUES ($1::timestamptz, $2, $3, $4, $5, $6::jsonb) RETURNING run_id",
                [
                    started.clone().into(),
                    outcome.into(),
                    report.live_nodes.into(),
                    report.reachable_nodes.into(),
                    mismatch_count.into(),
                    json!({ "mismatches": report.mismatches })
                        .to_string()
                        .into(),
                ],
            ))
            .await
            .map_err(internal)?
            .ok_or_else(|| internal("audit insert returned no row"))?;
        let run_id: i64 = row.try_get("", "run_id").map_err(internal)?;
        if !report.clean() {
            let kinds: Vec<_> = report.mismatches.iter().map(|m| m.kind).collect();
            txn.execute_raw(statement(
                "INSERT INTO mst2_retention_reclaim_halt (singleton, audit_run_id, reason) \
                 VALUES (1, $1, $2) ON CONFLICT (singleton) DO NOTHING",
                [
                    run_id.into(),
                    format!("mark audit run {run_id} found {}", kinds.join(", ")).into(),
                ],
            ))
            .await
            .map_err(internal)?;
        }
        Ok(run_id)
    }
    .await;
    report.run_id = finish(txn, write).await?;
    if !report.clean() {
        let total = AUDIT_FAILURES.fetch_add(1, Ordering::Relaxed) + 1;
        tracing::error!(
            run_id = report.run_id,
            mismatch_count,
            live_nodes = report.live_nodes,
            reachable_nodes = report.reachable_nodes,
            mismatches = %json!(report.mismatches),
            mst2_retention_audit_failures_total = total,
            "MST/2 retention mark audit failed; physical reclamation halted"
        );
    }
    Ok(report)
}

/// Clear the latch only on the evidence of a fresh clean audit.
pub async fn clear_reclamation_halt(
    repository: &PostgresRetentionRepository,
) -> Result<MarkAuditReport, SnapshotError> {
    let report = audit_marks(repository).await?;
    if !report.clean() {
        return Err(unavailable(
            "retention graph still fails its mark audit; reclamation stays halted",
        ));
    }
    repository
        .connection()
        .execute_raw(statement(
            "DELETE FROM mst2_retention_reclaim_halt WHERE singleton = 1",
            [],
        ))
        .await
        .map_err(internal)?;
    Ok(report)
}
