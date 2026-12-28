//! `RetentionStore` over PostgreSQL (issue #16, spec 10 §§5–6).
//!
//! The coordinator's store interface is synchronous, like the in-memory
//! store whose single mutex it replaces. This adapter runs every operation on
//! a runtime of its own, on a dedicated thread, against a pool that runtime
//! opened, so a caller blocking on the answer never stalls the I/O it waits
//! for. Call it from blocking contexts (`spawn_blocking` inside async code).
//!
//! Every mutation is one READ COMMITTED transaction under the retention
//! advisory lock (see `mst2_retention`), which gives the same serialization
//! point as the in-memory mutex:
//!
//! * `retain_group` writes nodes, unique edges and roots together; a replayed
//!   edge changes no counter and a DELETING node fails the whole group.
//! * `mark_deleting` is the `LIVE -> DELETING` CAS, rechecking roots and
//!   incoming edges under the lock, and commits its PENDING GC operation.
//! * `remove` completes that operation: edges, counters, log rows and the
//!   APPLIED receipt commit together, so a replay never subtracts twice.
//!
//! The trait methods cannot return errors. They fail closed instead: an
//! unknown answer never marks or removes anything and reads as "covered".

#[cfg(test)]
use std::sync::atomic::{AtomicBool, Ordering};
use std::{future::Future, pin::Pin, sync::Arc};

use sea_orm::{ConnectionTrait, DatabaseConnection, SqlxPostgresConnector, TransactionTrait};
use tokio::sync::mpsc::{UnboundedSender, unbounded_channel};

use super::{
    mst2_retention::{
        EdgePolicy, GcClaim, PostgresRetentionRepository, finish, integrity, internal, statement,
    },
    mst2_retention_maintenance::{MarkAuditReport, ReplayReport, RetentionGcReplayer, audit_marks},
};
use crate::ceres::snapshot::{
    error::SnapshotError,
    retention::{
        NodeState, Reaper, RetainedKind, RetentionEdge, RetentionNode, RetentionRoot,
        RetentionStore,
    },
};

/// Prefix of every GC operation this store mints. The replay worker only
/// finishes operations with this prefix; other writers own their own claims.
pub(crate) const COORDINATOR_GC_PREFIX: &str = "retention-gc:";

type Job = Pin<Box<dyn Future<Output = ()> + Send>>;

struct Bridge {
    jobs: Option<UnboundedSender<Job>>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        self.jobs.take();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

pub struct PostgresRetentionStore {
    // Dropped before the bridge: the pool goes away while its runtime runs.
    repository: PostgresRetentionRepository,
    bridge: Bridge,
    #[cfg(test)]
    fail_next_retain: Arc<AtomicBool>,
}

impl PostgresRetentionStore {
    pub fn connect(url: String) -> Result<Self, SnapshotError> {
        Self::open(move || async move { sea_orm::Database::connect(url).await.map_err(internal) })
    }

    /// Open the store with a pool created by `open` on the store's runtime.
    pub fn open<F, Fut>(open: F) -> Result<Self, SnapshotError>
    where
        F: FnOnce() -> Fut + Send + 'static,
        Fut: Future<Output = Result<DatabaseConnection, SnapshotError>> + 'static,
    {
        let (jobs, mut queue) = unbounded_channel::<Job>();
        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel(1);
        let thread = std::thread::Builder::new()
            .name("mst2-retention-store".into())
            .spawn(move || {
                let runtime = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(runtime) => runtime,
                    Err(error) => {
                        let _ = ready_tx.send(Err(internal(error)));
                        return;
                    }
                };
                runtime.block_on(async move {
                    let opened = open().await;
                    let ok = opened.is_ok();
                    let _ = ready_tx.send(opened);
                    if !ok {
                        return;
                    }
                    let mut running = tokio::task::JoinSet::new();
                    while let Some(job) = queue.recv().await {
                        running.spawn(job);
                        while running.try_join_next().is_some() {}
                    }
                    while running.join_next().await.is_some() {}
                });
            })
            .map_err(internal)?;
        let bridge = Bridge {
            jobs: Some(jobs),
            thread: Some(thread),
        };
        let connection = ready_rx
            .recv()
            .map_err(|_| internal("retention store runtime stopped during start"))??;
        Ok(Self {
            repository: PostgresRetentionRepository::new(connection),
            bridge,
            #[cfg(test)]
            fail_next_retain: Arc::default(),
        })
    }

    /// A second, independent store on the same database: a fresh pool on a
    /// fresh runtime, as after a process restart.
    pub fn reopen(&self) -> Result<Self, SnapshotError> {
        let options = self
            .repository
            .connection()
            .get_postgres_connection_pool()
            .connect_options()
            .as_ref()
            .clone();
        Self::open(move || async move {
            let pool = sea_orm::sqlx::postgres::PgPoolOptions::new()
                .max_connections(8)
                .connect_with(options)
                .await
                .map_err(internal)?;
            Ok(SqlxPostgresConnector::from_sqlx_postgres_pool(pool))
        })
    }

    pub fn repository(&self) -> &PostgresRetentionRepository {
        &self.repository
    }

    fn run<T, F, Fut>(&self, job: F) -> Result<T, SnapshotError>
    where
        T: Send + 'static,
        F: FnOnce(PostgresRetentionRepository) -> Fut,
        Fut: Future<Output = Result<T, SnapshotError>> + Send + 'static,
    {
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let work = job(self.repository.clone());
        let sender = self
            .bridge
            .jobs
            .as_ref()
            .ok_or_else(|| internal("retention store is closed"))?;
        sender
            .send(Box::pin(async move {
                let _ = tx.send(work.await);
            }))
            .map_err(|_| internal("retention store runtime stopped"))?;
        rx.recv()
            .map_err(|_| internal("retention store dropped an operation"))?
    }

    pub fn try_node(&self, id: &str) -> Result<Option<RetentionNode>, SnapshotError> {
        let id = id.to_owned();
        self.run(
            |repository| async move { repository.node(&id).await?.map(model_node).transpose() },
        )
    }

    pub fn try_root_covers(&self, node_id: &str) -> Result<bool, SnapshotError> {
        self.exists(
            "SELECT 1 FROM mst2_retention_root WHERE node_id = $1 LIMIT 1",
            node_id,
        )
    }

    pub fn try_live_incoming(&self, node_id: &str) -> Result<usize, SnapshotError> {
        let node_id = node_id.to_owned();
        self.run(|repository| async move {
            let row = repository
                .connection()
                .query_one_raw(statement(
                    "SELECT count(*) AS refs FROM mst2_retention_edge WHERE child_id = $1",
                    [node_id.into()],
                ))
                .await
                .map_err(internal)?
                .ok_or_else(|| internal("edge count returned no row"))?;
            let refs: i64 = row.try_get("", "refs").map_err(internal)?;
            usize::try_from(refs).map_err(internal)
        })
    }

    pub fn try_retain_group(
        &self,
        nodes: &[RetentionNode],
        edges: &[RetentionEdge],
        roots: &[RetentionRoot],
    ) -> Result<(), SnapshotError> {
        let (nodes, edges, roots) = (nodes.to_vec(), edges.to_vec(), roots.to_vec());
        #[cfg(test)]
        let fail = self.fail_next_retain.clone();
        self.run(|repository| async move {
            let txn = repository.connection().begin().await.map_err(internal)?;
            let result = PostgresRetentionRepository::retain_group_with_policy_in_txn(
                &txn,
                &nodes,
                &edges,
                &roots,
                EdgePolicy::Extend,
            )
            .await;
            #[cfg(test)]
            let result = result.and_then(|()| {
                if fail.swap(false, Ordering::SeqCst) {
                    Err(internal("injected retention commit failure"))
                } else {
                    Ok(())
                }
            });
            finish(txn, result).await
        })
    }

    /// The CAS: `true` only when this call moved the node `LIVE -> DELETING`.
    pub fn try_mark_deleting(&self, id: &str) -> Result<bool, SnapshotError> {
        let id = id.to_owned();
        let operation = format!("{COORDINATOR_GC_PREFIX}{}", uuid::Uuid::new_v4());
        self.run(|repository| async move {
            Ok(repository.mark_deleting(&operation, &id).await? == GcClaim::Marked)
        })
    }

    /// Finish the PENDING removal claiming `id`; `false` when none exists.
    pub fn try_remove(&self, id: &str) -> Result<bool, SnapshotError> {
        let id = id.to_owned();
        self.run(|repository| async move {
            let Some(operation) = repository.pending_operation(&id).await? else {
                return Ok(false);
            };
            repository.complete_gc(&operation).await?;
            Ok(true)
        })
    }

    pub fn try_release_root(&self, root: &RetentionRoot) -> Result<(), SnapshotError> {
        let root = root.clone();
        self.run(|repository| async move { repository.release_root(&root).await })
    }

    pub fn try_all_live(&self) -> Result<Vec<RetentionNode>, SnapshotError> {
        self.run(|repository| async move {
            let rows = repository
                .connection()
                .query_all_raw(statement(
                    "SELECT node_id, kind, bytes FROM mst2_retention_node \
                     WHERE state = 'LIVE' ORDER BY node_id",
                    [],
                ))
                .await
                .map_err(internal)?;
            rows.iter()
                .map(|row| {
                    row_node(
                        row.try_get("", "node_id").map_err(internal)?,
                        &row.try_get::<String>("", "kind").map_err(internal)?,
                        "LIVE",
                        row.try_get("", "bytes").map_err(internal)?,
                    )
                })
                .collect()
        })
    }

    pub fn try_children(&self, parent: &str) -> Result<Vec<String>, SnapshotError> {
        let parent = parent.to_owned();
        self.run(|repository| async move {
            repository
                .connection()
                .query_all_raw(statement(
                    "SELECT child_id FROM mst2_retention_edge WHERE parent_id = $1 ORDER BY child_id",
                    [parent.into()],
                ))
                .await
                .map_err(internal)?
                .iter()
                .map(|row| row.try_get("", "child_id").map_err(internal))
                .collect()
        })
    }

    /// Replay PENDING removals this store's coordinator left behind, e.g.
    /// after a crash between `mark_deleting` and `remove`.
    pub fn replay_pending(
        &self,
        reaper: Arc<dyn Reaper>,
        limit: u64,
    ) -> Result<ReplayReport, SnapshotError> {
        self.run(|repository| async move {
            RetentionGcReplayer::new(repository, reaper)
                .replay_pending(limit)
                .await
        })
    }

    /// One full-graph mark audit; a mismatch latches reclamation off.
    pub fn audit(&self) -> Result<MarkAuditReport, SnapshotError> {
        self.run(|repository| async move { audit_marks(&repository).await })
    }

    fn exists(&self, sql: &'static str, id: &str) -> Result<bool, SnapshotError> {
        let id = id.to_owned();
        self.run(|repository| async move {
            Ok(repository
                .connection()
                .query_one_raw(statement(sql, [id.into()]))
                .await
                .map_err(internal)?
                .is_some())
        })
    }
}

fn row_node(
    id: String,
    kind: &str,
    state: &str,
    bytes: i64,
) -> Result<RetentionNode, SnapshotError> {
    Ok(RetentionNode {
        id,
        kind: RetainedKind::parse(kind).ok_or_else(|| integrity("unknown retention node kind"))?,
        state: match state {
            "LIVE" => NodeState::Live,
            "DELETING" => NodeState::Deleting,
            _ => return Err(integrity("unknown retention node state")),
        },
        bytes: u64::try_from(bytes).map_err(|_| integrity("negative retention bytes"))?,
    })
}

pub(crate) fn model_node(
    model: crate::callisto::mst2_retention_node::Model,
) -> Result<RetentionNode, SnapshotError> {
    row_node(model.node_id, &model.kind, &model.state, model.bytes)
}

fn fail_closed<T>(operation: &str, result: Result<T, SnapshotError>, fallback: T) -> T {
    result.unwrap_or_else(|error| {
        tracing::error!(operation, %error, "MST/2 retention store failed closed");
        fallback
    })
}

impl RetentionStore for PostgresRetentionStore {
    fn node(&self, id: &str) -> Option<RetentionNode> {
        fail_closed("node", self.try_node(id), None)
    }

    fn root_covers(&self, node_id: &str) -> bool {
        // Unknown coverage protects the node.
        fail_closed("root_covers", self.try_root_covers(node_id), true)
    }

    fn live_incoming(&self, node_id: &str) -> usize {
        fail_closed("live_incoming", self.try_live_incoming(node_id), usize::MAX)
    }

    fn retain_group(
        &self,
        nodes: &[RetentionNode],
        edges: &[RetentionEdge],
        roots: &[RetentionRoot],
    ) -> Result<(), SnapshotError> {
        self.try_retain_group(nodes, edges, roots)
    }

    fn mark_deleting(&self, id: &str) -> bool {
        fail_closed("mark_deleting", self.try_mark_deleting(id), false)
    }

    fn remove(&self, id: &str) {
        // A failed removal stays PENDING; the replay worker finishes it.
        fail_closed("remove", self.try_remove(id).map(|_| ()), ());
    }

    fn release_root(&self, root: &RetentionRoot) {
        // Failing to release keeps coverage: retention lasts longer, no loss.
        fail_closed("release_root", self.try_release_root(root), ());
    }

    fn all_live(&self) -> Vec<RetentionNode> {
        fail_closed("all_live", self.try_all_live(), Vec::new())
    }

    fn children(&self, parent: &str) -> Vec<String> {
        // Reachability is only a candidate filter; the CAS rechecks edges.
        fail_closed("children", self.try_children(parent), Vec::new())
    }

    fn reclamation_guard(&self) -> Result<(), SnapshotError> {
        match self.run(|repository| async move { repository.reclamation_halt().await })? {
            Some(reason) => Err(integrity(&format!(
                "retention reclamation is halted by a failed mark audit: {reason}"
            ))),
            None => Ok(()),
        }
    }
}

#[cfg(test)]
impl PostgresRetentionStore {
    /// A store on a fresh, migrated per-test database.
    pub(crate) fn for_test() -> Self {
        Self::open(|| async {
            let temp = tempfile::TempDir::new().map_err(internal)?;
            let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
            <crate::jupiter::migration::Migrator as sea_orm_migration::MigratorTrait>::up(
                &db, None,
            )
            .await
            .map_err(internal)?;
            Ok(db)
        })
        .expect("PostgreSQL retention store")
    }

    pub(crate) fn connection_for_test(&self) -> &DatabaseConnection {
        self.repository.connection()
    }

    /// Run raw SQL on the store's runtime (test corruption and inspection).
    pub(crate) fn execute_for_test(&self, sql: &str) {
        let sql = sql.to_owned();
        self.run(|repository| async move {
            repository
                .connection()
                .execute_unprepared(&sql)
                .await
                .map(|_| ())
                .map_err(internal)
        })
        .expect("test SQL");
    }

    pub(crate) fn scalar_for_test(&self, sql: &str) -> i64 {
        let sql = sql.to_owned();
        self.run(|repository| async move {
            repository
                .connection()
                .query_one_raw(statement(&sql, []))
                .await
                .map_err(internal)?
                .ok_or_else(|| internal("no row"))?
                .try_get_by_index::<i64>(0)
                .map_err(internal)
        })
        .expect("test scalar")
    }
}

#[cfg(test)]
impl crate::ceres::snapshot::retention::rules::RuleStore for PostgresRetentionStore {
    fn fail_next_retain_for_test(&self) {
        self.fail_next_retain.store(true, Ordering::SeqCst);
    }
}

#[cfg(test)]
#[path = "mst2_retention_store_tests.rs"]
mod tests;
