//! Issue #16 against PostgreSQL. Spec 16 §6 GC coverage (the spec text is
//! not vendored here; ids follow the issue's acceptance list):
//!
//! | id    | behavior                                              | test |
//! |-------|-------------------------------------------------------|------|
//! | GC-01 | data is collected only after every root releases       | `gc_01_*` + rules |
//! | GC-02 | a shared or repeated edge counts and decrements once   | `gc_02_*` + rules |
//! | GC-03 | retain racing collect ends in one legal outcome        | `gc_03_*` + rules |
//! | GC-04 | Git double retention (GitRetentionPort)                | `mst2_git_retention::tests::gc_04_*` |
//! | GC-05 | evicted frames rebuild from the fixed view             | `snapshot_frame_cache_tests::gc_05_*` |
//! | GC-06 | crash between mark and remove replays exactly once     | `gc_06_*` |
//! | GC-07 | a mark-audit mismatch halts reclamation and reports    | `gc_07_*` |
//! | GC-08 | DELETING is terminal until cleanup and explicit rebuild | `gc_08_*` + rules |
//! | GC-09 | space pressure refuses new prepares, keeps lease data  | `native_metadata_install::tests::gc_09_*` |
//! | GC-10 | default reclamation fails closed                       | `gc_10_*` + rules |

use std::{
    sync::{Arc, Barrier},
    thread,
};

use super::*;
use crate::ceres::snapshot::{
    error::SnapshotErrorCode,
    retention::{
        NoopReaper, RetentionCoordinator,
        rules::{node, retention_rule_tests},
    },
};

// Every coordinator rule of `ceres::snapshot::retention`, against PostgreSQL.
mod coordinator_rules {
    use super::*;

    retention_rule_tests!(PostgresRetentionStore::for_test);
}

struct Delete;
impl Reaper for Delete {
    fn reap(&self, _n: &RetentionNode) -> Result<(), SnapshotError> {
        Ok(())
    }
    fn physical(&self) -> bool {
        true
    }
}

/// The process "dies" after the CAS committed and before the reaper ran.
struct CrashAfterMark;
impl Reaper for CrashAfterMark {
    fn reap(&self, _n: &RetentionNode) -> Result<(), SnapshotError> {
        Err(SnapshotError::new(
            SnapshotErrorCode::Internal,
            "simulated crash between mark_deleting and remove",
        ))
    }
    fn physical(&self) -> bool {
        true
    }
}

fn log_rows(store: &PostgresRetentionStore, step: &str, node: &str) -> i64 {
    store.scalar_for_test(&format!(
        "SELECT count(*) FROM mst2_retention_gc_log WHERE step = '{step}' AND node_id = '{node}'"
    ))
}

fn incoming(store: &PostgresRetentionStore, node: &str) -> i64 {
    store.scalar_for_test(&format!(
        "SELECT incoming_refs FROM mst2_retention_node WHERE node_id = '{node}'"
    ))
}

#[test]
fn gc_01_collection_waits_for_every_lease_pin_and_prepare_root() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    let roots = [
        RetentionRoot::Lease("l".into()),
        RetentionRoot::Pin("p".into()),
        RetentionRoot::Prepare("op".into()),
    ];
    c.store().retain(node("leaf", 4), &[], &roots).unwrap();
    for root in &roots {
        assert!(c.collect(&NoopReaper).unwrap().unreachable.is_empty());
        c.release(root);
    }
    assert_eq!(
        c.collect(&NoopReaper).unwrap().unreachable,
        vec!["leaf".to_string()]
    );
}

#[test]
fn gc_02_shared_and_duplicate_edges_count_and_decrement_once() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    c.store().retain(node("p1", 0), &[], &[]).unwrap();
    c.store()
        .retain(node("p2", 0), &[], &[RetentionRoot::Pin("keep".into())])
        .unwrap();
    for _ in 0..3 {
        c.retain(node("shared", 7), &["p1".into(), "p2".into()], &[])
            .unwrap();
    }
    assert_eq!(incoming(c.store(), "shared"), 2);
    let report = c.collect(&Delete).unwrap();
    assert_eq!(report.reaped, vec!["p1".to_string()]);
    assert_eq!(incoming(c.store(), "shared"), 1);
    assert_eq!(log_rows(c.store(), "edge_remove", "p1"), 1);
    assert_eq!(log_rows(c.store(), "ref_decrement", "p1"), 1);
    assert_eq!(log_rows(c.store(), "node_remove", "p1"), 1);
}

#[test]
fn gc_03_concurrent_retain_and_collect_end_in_one_legal_outcome() {
    let c = Arc::new(RetentionCoordinator::new(PostgresRetentionStore::for_test()));
    c.store()
        .retain(
            node("anchor", 0),
            &[],
            &[RetentionRoot::Lease("hold".into())],
        )
        .unwrap();
    let mut retained = 0;
    let mut collected = 0;
    for round in 0..12 {
        let id = format!("candidate-{round}");
        c.store().retain(node(&id, 1), &[], &[]).unwrap();
        let barrier = Arc::new(Barrier::new(2));
        let collector = {
            let (c, barrier) = (c.clone(), barrier.clone());
            thread::spawn(move || {
                barrier.wait();
                c.collect(&NoopReaper)
            })
        };
        barrier.wait();
        // Odd rounds race an edge, even rounds race a root.
        let acquired = if round % 2 == 1 {
            c.retain(node(&id, 1), &["anchor".into()], &[])
        } else {
            c.pin_root(
                &RetentionRoot::Lease(format!("late-{round}")),
                &[node(&id, 1)],
            )
        };
        let report = collector.join().unwrap().unwrap();
        let state = c.store().node(&id).unwrap().state;
        let marked = report.unreachable.contains(&id);
        match acquired {
            Ok(()) => {
                assert!(!marked, "an acquisition that committed was collected");
                assert_eq!(state, NodeState::Live);
                assert!(c.is_retained(&id));
                retained += 1;
            }
            Err(error) => {
                assert_eq!(error.code, SnapshotErrorCode::ObjectUnavailable);
                assert!(marked);
                assert_eq!(state, NodeState::Deleting);
                collected += 1;
            }
        }
        // Never a DELETING node with a live incoming edge or a root.
        assert_eq!(
            c.store().scalar_for_test(
                "SELECT count(*) FROM mst2_retention_node n WHERE n.state = 'DELETING' AND \
                 (EXISTS (SELECT 1 FROM mst2_retention_edge e WHERE e.child_id = n.node_id) \
                  OR EXISTS (SELECT 1 FROM mst2_retention_root r WHERE r.node_id = n.node_id))"
            ),
            0
        );
    }
    assert_eq!(retained + collected, 12);
    assert!(c.store().audit().unwrap().clean());
}

#[test]
fn gc_06_crash_between_mark_and_remove_replays_exactly_once() {
    let crashed = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    crashed
        .store()
        .retain(node("parent", 5), &[], &[RetentionRoot::Lease("l".into())])
        .unwrap();
    crashed
        .retain(node("child", 3), &["parent".into()], &[])
        .unwrap();
    crashed.release(&RetentionRoot::Lease("l".into()));
    assert!(crashed.collect(&CrashAfterMark).is_err());
    let first = crashed.store();
    assert_eq!(first.node("parent").unwrap().state, NodeState::Deleting);
    assert_eq!(incoming(first, "child"), 1);
    assert_eq!(log_rows(first, "mark", "parent"), 1);

    // Restart: a new pool and runtime on the same database replays.
    let restarted = first.reopen().unwrap();
    let reaper: Arc<dyn Reaper> = Arc::new(Delete);
    let report = restarted.replay_pending(reaper.clone(), 10).unwrap();
    assert_eq!(report.completed, vec!["parent".to_string()]);
    assert!(restarted.node("parent").is_none());
    assert_eq!(incoming(&restarted, "child"), 0);

    // A second replay and a stale `remove` from the old process are no-ops.
    let again = restarted.replay_pending(reaper, 10).unwrap();
    assert!(again.completed.is_empty() && again.already_applied == 0);
    first.remove("parent");
    assert_eq!(incoming(first, "child"), 0);
    assert_eq!(log_rows(first, "edge_remove", "parent"), 1);
    assert_eq!(log_rows(first, "ref_decrement", "parent"), 1);
    assert_eq!(log_rows(first, "node_remove", "parent"), 1);
    // Replaying the receipt itself reports APPLIED without changing counts.
    let op = first.scalar_for_test(
        "SELECT count(*) FROM mst2_retention_gc_op WHERE node_id = 'parent' AND state = 'APPLIED'",
    );
    assert_eq!(op, 1);
    assert!(first.audit().unwrap().clean());
    // The child is now collectable exactly once.
    let c = RetentionCoordinator::new(restarted);
    assert_eq!(
        c.collect(&Delete).unwrap().reaped,
        vec!["child".to_string()]
    );
    assert_eq!(log_rows(c.store(), "node_remove", "child"), 1);
}

#[test]
fn gc_06_a_second_decrement_for_one_edge_aborts_the_removal() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    let store = c.store();
    c.store().retain(node("parent", 1), &[], &[]).unwrap();
    c.retain(node("child", 1), &["parent".into()], &[]).unwrap();
    assert!(store.mark_deleting("parent"));
    let operation = store
        .run(|repository| async move { repository.pending_operation("parent").await })
        .unwrap()
        .unwrap();
    // A forged earlier subtraction for the same operation and child.
    store.execute_for_test(&format!(
        "INSERT INTO mst2_retention_gc_log (operation_id, step, node_id, subject_id, delta) \
         VALUES ('{operation}', 'edge_remove', 'parent', 'child', -1)"
    ));
    assert!(store.try_remove("parent").is_err());
    assert_eq!(store.node("parent").unwrap().state, NodeState::Deleting);
    assert_eq!(incoming(store, "child"), 1, "nothing was subtracted");
    assert!(
        store
            .execute_unprepared_for_test("DELETE FROM mst2_retention_gc_log")
            .is_err(),
        "the GC log is append-only"
    );
}

#[test]
fn gc_07_mark_audit_halts_reclamation_on_a_corrupt_count() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    let store = c.store();
    c.store()
        .retain(node("root", 1), &[], &[RetentionRoot::Pin("p".into())])
        .unwrap();
    c.retain(node("child", 2), &["root".into()], &[]).unwrap();
    c.store().retain(node("orphan", 3), &[], &[]).unwrap();
    let clean = store.audit().unwrap();
    assert!(clean.clean(), "{clean:?}");
    assert_eq!((clean.live_nodes, clean.reachable_nodes), (3, 2));

    // Corrupt one recorded count: the stored counter claims no reference.
    store.execute_for_test(
        "UPDATE mst2_retention_node SET incoming_refs = 0 WHERE node_id = 'child'",
    );
    let failures = super::super::mst2_retention_maintenance::mark_audit_failures();
    let report = store.audit().unwrap();
    assert!(!report.clean());
    assert_eq!(report.mismatches[0].kind, "incoming_ref_count");
    assert_eq!(report.mismatches[0].sample, vec!["child".to_string()]);
    assert!(super::super::mst2_retention_maintenance::mark_audit_failures() > failures);
    assert_eq!(
        store.scalar_for_test(
            "SELECT count(*) FROM mst2_retention_audit WHERE outcome = 'MISMATCH'"
        ),
        1
    );

    // Physical reclamation stops at once: no pass, claim, removal or replay.
    let error = c.collect(&Delete).unwrap_err();
    assert_eq!(error.code, SnapshotErrorCode::IntegrityError);
    assert!(!store.mark_deleting("orphan"));
    assert_eq!(store.node("orphan").unwrap().state, NodeState::Live);
    assert!(store.replay_pending(Arc::new(Delete), 10).unwrap().halted);
    // The latch survives a restart and a clean audit is needed to lift it.
    let restarted = store.reopen().unwrap();
    assert!(restarted.reclamation_guard().is_err());
    restarted.execute_for_test(
        "UPDATE mst2_retention_node SET incoming_refs = 1 WHERE node_id = 'child'",
    );
    restarted
        .run(|repository| async move {
            super::super::mst2_retention_maintenance::clear_reclamation_halt(&repository).await
        })
        .unwrap();
    let c = RetentionCoordinator::new(restarted);
    assert_eq!(
        c.collect(&Delete).unwrap().reaped,
        vec!["orphan".to_string()]
    );
}

#[test]
fn gc_08_deleting_is_terminal_until_cleanup_and_explicit_rebuild() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    let store = c.store();
    c.store().retain(node("x", 2), &[], &[]).unwrap();
    assert!(store.mark_deleting("x"));
    // No re-reference, no revival, no rebuild while cleanup is pending.
    for attempt in [
        c.pin_root(&RetentionRoot::Lease("l".into()), &[node("x", 2)]),
        c.store().retain(node("x", 2), &[], &[]),
    ] {
        assert_eq!(
            attempt.unwrap_err().code,
            SnapshotErrorCode::ObjectUnavailable
        );
    }
    assert!(store.repository_rebuild_for_test("x").is_err());
    assert!(store.try_remove("x").unwrap());
    // Removed: the tombstone still refuses the identity...
    assert_eq!(
        c.store().retain(node("x", 2), &[], &[]).unwrap_err().code,
        SnapshotErrorCode::ObjectUnavailable
    );
    // ...until an explicit rebuild.
    store.repository_rebuild_for_test("x").unwrap();
    store.repository_rebuild_for_test("x").unwrap();
    c.store().retain(node("x", 2), &[], &[]).unwrap();
    assert_eq!(store.node("x").unwrap().state, NodeState::Live);
    assert_eq!(log_rows(store, "rebuild", "x"), 1);
    assert!(store.audit().unwrap().clean());
}

#[test]
fn gc_10_default_reclamation_fails_closed() {
    let c = RetentionCoordinator::new(PostgresRetentionStore::for_test());
    let store = c.store();
    c.store().retain(node("p", 1), &[], &[]).unwrap();
    c.retain(node("ch", 1), &["p".into()], &[]).unwrap();
    // NoopReaper marks but never removes, so the parent keeps its child.
    let report = c.collect(&NoopReaper).unwrap();
    assert_eq!(report.unreachable, vec!["p".to_string()]);
    assert!(report.reaped.is_empty());
    let replay = store.replay_pending(Arc::new(NoopReaper), 10).unwrap();
    assert_eq!((replay.deferred, replay.completed.len()), (1, 0));
    assert_eq!(incoming(store, "ch"), 1);
    assert_eq!(store.node("ch").unwrap().state, NodeState::Live);
    // A store that cannot answer protects: unknown means covered and
    // referenced, and nothing is marked.
    fn unknown<T>() -> Result<T, SnapshotError> {
        Err(internal("database unavailable"))
    }
    assert!(fail_closed("root_covers", unknown(), true));
    assert_eq!(
        fail_closed("live_incoming", unknown(), usize::MAX),
        usize::MAX
    );
    assert!(!fail_closed("mark_deleting", unknown(), false));
    assert!(
        PostgresRetentionStore::open(|| async {
            Err::<DatabaseConnection, _>(internal("database unavailable"))
        })
        .is_err()
    );
}

impl PostgresRetentionStore {
    fn repository_rebuild_for_test(&self, id: &str) -> Result<(), SnapshotError> {
        let id = id.to_owned();
        self.run(|repository| async move { repository.rebuild_removed(&id).await })
    }

    fn execute_unprepared_for_test(&self, sql: &str) -> Result<(), SnapshotError> {
        let sql = sql.to_owned();
        self.run(|repository| async move {
            repository
                .connection()
                .execute_unprepared(&sql)
                .await
                .map(|_| ())
                .map_err(internal)
        })
    }
}
