use std::sync::Arc;

use sea_orm_migration::MigratorTrait;

use super::*;
use crate::{
    ceres::snapshot::{
        git_retention::{GitPruneOutcome, check_reclamation_startup, prune_shared_git_object},
        retention::{NodeState, RetainedKind, RetentionEdge, RetentionNode, RetentionRoot},
    },
    config::{Mst2Config, Mst2ReclamationMode},
    jupiter::{migration::Migrator, tests::test_db_connection},
    orbit_api::object_storage::{ObjectKey, ObjectNamespace},
};

fn node(id: &str, kind: RetainedKind) -> RetentionNode {
    RetentionNode {
        id: id.into(),
        kind,
        state: NodeState::Live,
        bytes: 3,
    }
}

async fn raw_exists(git: &crate::jupiter::service::git_service::GitService, oid: &str) -> bool {
    git.obj_storage
        .inner
        .get_stream(&ObjectKey {
            namespace: ObjectNamespace::Git,
            key: oid.to_owned(),
        })
        .await
        .is_ok()
}

/// GC-04 (spec 16 §6, Git double retention): a shared raw blob that a live
/// lease references through the retention graph is kept under the stronger
/// mode, and becomes eligible only once the lease and every reference from
/// a LIVE parent are gone. The claim then fences MST/2 off the identity.
#[tokio::test]
async fn gc_04_shared_raw_blob_is_kept_while_a_lease_references_it() {
    let temp = tempfile::TempDir::new().unwrap();
    let db = test_db_connection(temp.path()).await;
    Migrator::up(&db, None).await.unwrap();
    let git = crate::jupiter::service::git_service::GitService::mock();
    let oid = git
        .save_object_from_raw(b"shared raw blob".to_vec().into())
        .await
        .unwrap();
    let object = git_object_node_id(&oid);
    let lease = RetentionRoot::Lease("gc-04".into());
    let repository = PostgresRetentionRepository::new(db.clone());
    repository
        .retain_group(
            &[node("page:gc-04", RetainedKind::Page)],
            &[],
            std::slice::from_ref(&lease),
        )
        .await
        .unwrap();
    let txn = db.begin().await.unwrap();
    PostgresRetentionRepository::retain_group_with_policy_in_txn(
        &txn,
        &[node(&object, RetainedKind::VerifiedObject)],
        &[RetentionEdge {
            parent: "page:gc-04".into(),
            child: object.clone(),
        }],
        &[],
        super::super::mst2_retention::EdgePolicy::Extend,
    )
    .await
    .unwrap();
    txn.commit().await.unwrap();

    let port: Arc<dyn GitRetentionPort> = Arc::new(PostgresGitRetentionPort::new(db.clone()));
    let config = Mst2Config {
        reclamation_mode: Mst2ReclamationMode::DerivedAndSharedGit,
        ..Default::default()
    };
    check_reclamation_startup(&config, Some(&port)).unwrap();
    assert_eq!(
        port.check(&oid, GitGcAction::Prune).await.unwrap(),
        GitRetentionDecision::Keep(vec![KeepReason::ReachableRetentionNode])
    );
    let kept = prune_shared_git_object(&config, port.as_ref(), &git.obj_storage, &oid)
        .await
        .unwrap();
    assert_eq!(
        kept,
        GitPruneOutcome::Kept(vec![KeepReason::ReachableRetentionNode])
    );
    assert!(raw_exists(&git, &oid).await, "a live lease keeps the blob");

    // Releasing the lease is not enough: the page still references the
    // object until MST/2 itself removes the page.
    repository.release_root(&lease).await.unwrap();
    assert!(matches!(
        port.check(&oid, GitGcAction::Prune).await.unwrap(),
        GitRetentionDecision::Keep(_)
    ));
    assert_eq!(
        repository
            .mark_deleting("gc-04-page", "page:gc-04")
            .await
            .unwrap(),
        GcClaim::Marked
    );
    repository.complete_gc("gc-04-page").await.unwrap();
    assert_eq!(
        port.check(&oid, GitGcAction::Prune).await.unwrap(),
        GitRetentionDecision::Clear
    );
    assert_eq!(
        prune_shared_git_object(&config, port.as_ref(), &git.obj_storage, &oid)
            .await
            .unwrap(),
        GitPruneOutcome::Pruned
    );
    assert!(
        !raw_exists(&git, &oid).await,
        "eligible once roots are gone"
    );

    // The deleted object's identity is tombstoned: MST/2 cannot re-reference
    // it without an explicit rebuild.
    assert_eq!(
        repository
            .retain_group(&[node(&object, RetainedKind::VerifiedObject)], &[], &[])
            .await
            .unwrap_err()
            .code,
        crate::ceres::snapshot::error::SnapshotErrorCode::ObjectUnavailable
    );
    repository.rebuild_removed(&object).await.unwrap();
    repository
        .retain_group(&[node(&object, RetainedKind::VerifiedObject)], &[], &[])
        .await
        .unwrap();
    // Re-imported later and unreferenced again, the object can be pruned again.
    let oid_again = git
        .save_object_from_raw(b"shared raw blob".to_vec().into())
        .await
        .unwrap();
    assert_eq!(oid_again, oid);
    assert_eq!(
        prune_shared_git_object(&config, port.as_ref(), &git.obj_storage, &oid)
            .await
            .unwrap(),
        GitPruneOutcome::Pruned
    );
    assert!(!raw_exists(&git, &oid).await);
}

#[tokio::test]
async fn git_claim_fences_a_concurrent_acquisition_until_completed() {
    let temp = tempfile::TempDir::new().unwrap();
    let db = test_db_connection(temp.path()).await;
    Migrator::up(&db, None).await.unwrap();
    let port = PostgresGitRetentionPort::new(db.clone());
    let oid = "a".repeat(40);
    let object = git_object_node_id(&oid);
    let GitDeletionClaim::Claimed { operation_id } =
        port.claim_deletion(&oid, GitGcAction::Prune).await.unwrap()
    else {
        panic!("an unknown object is clear");
    };
    // While Git deletes, the identity is DELETING: an acquisition fails.
    let repository = PostgresRetentionRepository::new(db.clone());
    assert_eq!(
        repository
            .retain_group(
                &[node(&object, RetainedKind::VerifiedObject)],
                &[],
                &[RetentionRoot::Lease("late".into())],
            )
            .await
            .unwrap_err()
            .code,
        crate::ceres::snapshot::error::SnapshotErrorCode::ObjectUnavailable
    );
    assert_eq!(
        port.check(&oid, GitGcAction::Prune).await.unwrap(),
        GitRetentionDecision::Keep(vec![KeepReason::RetentionClaimPending])
    );
    port.complete_deletion(&operation_id).await.unwrap();
    port.complete_deletion(&operation_id).await.unwrap();
    assert!(
        port.check(&"z".repeat(40), GitGcAction::Prune)
            .await
            .is_err()
    );
}
