// Issue #14 (`Spec 16 §4 PUB-01..12`) DB-backed acceptance tests across all wired
// MST/2 publication writers: trunk push, CL merge, ImportRepo attach/update/detach,
// ImportRepo tag receive-pack, import registry register/relabel/remove, release
// tag API management, admin/ACL/backfill bypass guards, concurrent CAS conflicts,
// idempotent replay (`PUB-11`), and crash/failure atomicity.
use std::str::FromStr;

use crate::callisto::git_repo;

async fn count_receipts(storage: &crate::jupiter::storage::Storage) -> (u64, u64, u64) {
    let mono = storage.mono_storage();
    let db = mono.get_connection();
    (
        mst2_publication::Entity::find().count(db).await.unwrap(),
        mst2_publication_outbox::Entity::find().count(db).await.unwrap(),
        mst2_native_publication::Entity::find().count(db).await.unwrap(),
    )
}

async fn count_receipts_for_op_prefix(
    storage: &crate::jupiter::storage::Storage,
    op_prefix: &str,
) -> (u64, u64) {
    let mono = storage.mono_storage();
    let db = mono.get_connection();
    let r = mst2_publication::Entity::find()
        .filter(mst2_publication::Column::OperationId.starts_with(op_prefix))
        .count(db)
        .await
        .unwrap();
    let o = mst2_publication_outbox::Entity::find()
        .filter(mst2_publication_outbox::Column::OperationId.starts_with(op_prefix))
        .count(db)
        .await
        .unwrap();
    (r, o)
}

#[tokio::test]
async fn pub_01_trunk_push_publishes_receipt_outbox_and_native_head() {
    let (_temp, storage, tip, path) = native_fixture().await;
    let mono = storage.mono_storage();
    let (new_oid, payload) = save_same_tree_commit(&storage, &tip).await;
    let id = wh03_enqueue_push(&storage, &path, &tip.id.to_string(), &new_oid, &payload).await;
    assert!(matches!(
        wh03_exec(&storage, id).await,
        ExecuteOutcome::Done {
            root_cas_writes: 1,
            ..
        }
    ));
    assert_eq!(count_receipts(&storage).await, (1, 1, 1));
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 1);
    let head = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();
    assert_eq!(head.token.sequence, 1);
    let receipt = mst2_publication::Entity::find()
        .one(mono.get_connection())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(receipt.writer_kind, "trunk_push");
}

#[tokio::test]
async fn pub_02_cl_merge_publishes_receipt_outbox_and_native_head() {
    let (_temp, storage, tip, path) = native_fixture().await;
    let mono = storage.mono_storage();
    let cl_link = format!("CL-PUB02-{}", uuid::Uuid::new_v4().simple());
    let new_blob = storage
        .git_service
        .save_object_from_raw(Bytes::from_static(b"pub02 merged"))
        .await
        .unwrap();
    let cl_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![
        wh03_blob_item("file.txt", &new_blob),
    ])
    .unwrap();
    let cl_tip = git_internal::internal::object::commit::Commit::from_tree_id(
        cl_tree.id,
        vec![tip.id],
        "cl pub02",
    );
    mono.save_mega_trees(vec![cl_tree], cl_tip.id, None).await.unwrap();
    mono.save_mega_commits(vec![cl_tip.clone()], None).await.unwrap();
    let cl = storage
        .cl_storage()
        .new_cl_model(
            &path,
            &cl_link,
            "pub02 merge",
            MEGA_BRANCH_NAME,
            &tip.id.to_string(),
            &cl_tip.id.to_string(),
            "pub02-actor",
        )
        .await
        .unwrap();
    let EnqueueOutcome::Inserted { id } = storage
        .push_queue_service
        .enqueue(EnqueueRequest {
            kind: PushQueueKindEnum::Merge,
            operation_id: merge_operation_id(&cl_link),
            path: path.clone(),
            old_id: tip.id.to_string(),
            new_id: cl_tip.id.to_string(),
            requester: Some("pub02-actor".into()),
            payload: json!({
                "cl_link": cl_link,
                "authz_principal": "pub02-actor",
                "execution_actor": "pub02-actor",
                "expected_head_revision": cl.head_revision
            }),
            ref_name: None,
            is_delete: false,
        })
        .await
        .unwrap()
    else {
        panic!("merge enqueue must insert");
    };
    assert_eq!(
        storage.push_queue_service.storage().claim_for_execution(id).await.unwrap(),
        ClaimOutcome::Claimed
    );
    let merge_ctx = MergeExecContext {
        storage: storage.clone(),
        git_object_cache: Arc::new(crate::ceres::api_service::cache::GitObjectCache {
            connection: crate::jupiter::tests::test_redis_manager().await,
            prefix: String::new(),
        }),
        abort_before_cl_status: false,
        pause_after_apply: Duration::ZERO,
        pause_after_apply_barrier: None,
    };
    let outcome = storage
        .push_queue_service
        .execute_b3(
            ExecuteRequest {
                id,
                ..Default::default()
            },
            None,
            Some(&merge_ctx),
            None,
        )
        .await
        .unwrap();
    assert!(matches!(
        outcome,
        ExecuteOutcome::Done {
            root_cas_writes: 1,
            ..
        }
    ));
    assert_eq!(count_receipts(&storage).await, (1, 1, 1));
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 1);
    let rec = mst2_publication::Entity::find()
        .one(mono.get_connection())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(rec.writer_kind, "trunk_merge");
    assert_eq!(rec.operation_id, format!("mst2:trunk-queue:{id}"));
}

#[tokio::test]
async fn pub_03_attach_first_mount_publishes_receipt_outbox_and_native_head() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let imp_path = format!("/third-party/pub03-{}", uuid::Uuid::new_v4().simple());
    let (repo, c1) = fu16_mount(&storage, &imp_path).await;
    assert_eq!(repo.repo_path, imp_path);
    // Register emits 1 import_registry receipt (no native cert), mount emits 1 trunk_attach + native cert.
    assert_eq!(count_receipts(&storage).await, (2, 2, 1));
    assert_eq!(mono.publication_sequence(&imp_path).await.unwrap(), 2);
    let head = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();
    assert_eq!(head.token.sequence, 1);
    let attach_rec = mst2_publication::Entity::find()
        .filter(mst2_publication::Column::WriterKind.eq("trunk_attach"))
        .one(mono.get_connection())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(attach_rec.namespace, imp_path);
    assert_eq!(attach_rec.new_oid, head.root.commit);
    assert_eq!(attach_rec.native_certificate_version, Some(1));
    assert_ne!(c1, ZERO_ID);
}

#[tokio::test]
async fn pub_04_attach_ref_update_publishes_without_root_move() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let imp_path = format!("/third-party/pub04-{}", uuid::Uuid::new_v4().simple());
    let (repo, c1) = fu16_mount(&storage, &imp_path).await;
    let head_after_mount = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();

    let c2_blob = git_internal::internal::object::blob::Blob::from_content("pub04 c2");
    let c2_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![
        git_internal::internal::object::tree::TreeItem {
            mode: git_internal::internal::object::tree::TreeItemMode::Blob,
            id: c2_blob.id,
            name: "README.md".to_owned(),
        },
    ])
    .unwrap();
    let c1_hash = git_internal::hash::ObjectHash::from_str(&c1).unwrap();
    let c2 = git_internal::internal::object::commit::Commit::from_tree_id(
        c2_tree.id,
        vec![c1_hash],
        "pub04 update",
    );
    storage
        .import_service
        .save_entry(
            repo.repo_id,
            &imp_path,
            vec![git_internal::internal::metadata::MetaAttached {
                inner: git_internal::internal::pack::entry::Entry::from(c2.clone()),
                meta: git_internal::internal::metadata::EntryMeta::default(),
            }],
        )
        .await
        .unwrap();
    let update = fu13_attach(
        &storage,
        &repo,
        vec![fu12_cmd("refs/heads/main", "Update", &c1, &c2.id.to_string())],
        &c2.id.to_string(),
    )
    .await;
    assert!(matches!(
        update,
        ExecuteOutcome::Done {
            root_cas_writes: 0,
            ..
        }
    ));
    let head_after_update = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();
    assert_eq!(head_after_update.token, head_after_mount.token);
    assert_eq!(count_receipts(&storage).await, (3, 3, 1));
    assert_eq!(mono.publication_sequence(&imp_path).await.unwrap(), 3);
}

#[tokio::test]
async fn pub_05_detach_owned_moves_root_and_unowned_keeps_native_head() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();

    // Owned mounted repo -> detach moves root `/` and publishes trunk_detach + native certificate.
    let imp_owned = format!("/third-party/pub05-owned-{}", uuid::Uuid::new_v4().simple());
    let (repo_owned, _) = fu16_mount(&storage, &imp_owned).await;
    let EnqueueOutcome::Inserted { id: det_id } = fu16_enqueue_detach(&storage, &repo_owned, Some("alice")).await else {
        panic!("detach must insert");
    };
    assert!(matches!(
        fu16_execute(&storage, det_id).await,
        ExecuteOutcome::Done {
            root_cas_writes: 1,
            ..
        }
    ));
    let head_after_owned = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();
    assert_eq!(head_after_owned.token.sequence, 2);
    let detach_rec = mst2_publication::Entity::find()
        .filter(mst2_publication::Column::WriterKind.eq("trunk_detach"))
        .one(mono.get_connection())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(detach_rec.namespace, imp_owned);
    assert_eq!(detach_rec.native_certificate_version, Some(1));

    // Registered-only (unmounted) repo -> detach deletes repo metadata without moving `/` or native head.
    let imp_unmounted = format!("/third-party/pub05-bare-{}", uuid::Uuid::new_v4().simple());
    let (repo_bare, _) = fu16_register(&storage, &imp_unmounted).await;
    let EnqueueOutcome::Inserted { id: det_bare_id } =
        fu16_enqueue_detach(&storage, &repo_bare, Some("bob")).await
    else {
        panic!("bare detach must insert");
    };
    assert!(matches!(
        fu16_execute(&storage, det_bare_id).await,
        ExecuteOutcome::Done {
            root_cas_writes: 0,
            ..
        }
    ));
    let head_after_bare = mono.read_native_publication_head(NATIVE_INSTANCE).await.unwrap();
    assert_eq!(head_after_bare.token, head_after_owned.token);
}

#[tokio::test]
async fn pub_06_import_receive_pack_tags_publish_atomically_and_block_immutable() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let imp_path = format!("/third-party/pub06-{}", uuid::Uuid::new_v4().simple());
    let (repo, c1) = fu16_register(&storage, &imp_path).await;
    let ir = crate::ceres::pack::import_repo::ImportRepo {
        storage: storage.clone(),
        repo: repo.clone(),
        command_list: std::sync::Mutex::new(Vec::new()),
        git_object_cache: Arc::new(crate::ceres::api_service::cache::GitObjectCache {
            connection: crate::jupiter::tests::test_redis_manager().await,
            prefix: String::new(),
        }),
        receive_pack_extra_timings_ms: std::sync::Mutex::new(Vec::new()),
    };

    use crate::ceres::pack::RepoHandler;
    use crate::ceres::protocol::import_refs::RefCommand;
    let create_cmd = RefCommand::new(ZERO_ID.to_owned(), c1.clone(), "refs/tags/v1.0.0".to_owned());
    ir.update_refs(&create_cmd).await.unwrap();
    let prefix = format!("mst2:import-tag:{}:", repo.repo_id);
    assert_eq!(count_receipts_for_op_prefix(&storage, &prefix).await, (1, 1));
    assert_eq!(mono.publication_sequence(&imp_path).await.unwrap(), 2);

    // Mutating / deleting published immutable release tag via receive-pack fails closed.
    let del_cmd = RefCommand::new(c1.clone(), ZERO_ID.to_owned(), "refs/tags/v1.0.0".to_owned());
    let del_err = ir.update_refs(&del_cmd).await.unwrap_err().to_string();
    assert!(del_err.contains("MST2_PUBLICATION_CONFLICT"), "{del_err}");
    assert_eq!(count_receipts_for_op_prefix(&storage, &prefix).await, (1, 1));
}

#[tokio::test]
async fn pub_07_import_registry_add_relabel_and_remove_publish_receipts() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let git_db = storage.git_db_storage();
    let raw_path = format!("/third-party/pub07-{}", uuid::Uuid::new_v4().simple());
    let repo = crate::ceres::protocol::repo::Repo::new(std::path::PathBuf::from(&raw_path), false).unwrap();
    let model: git_repo::Model = repo.clone().into();
    git_db.register_import_repo(model).await.unwrap();
    assert_eq!(mono.publication_sequence(&raw_path).await.unwrap(), 1);

    let relabeled = format!("{raw_path}-renamed");
    git_db.relabel_git_repo_path(repo.repo_id, &relabeled).await.unwrap();
    assert_eq!(mono.publication_sequence(&relabeled).await.unwrap(), 1);

    let reg_count = mst2_publication::Entity::find()
        .filter(mst2_publication::Column::WriterKind.eq("import_registry"))
        .count(mono.get_connection())
        .await
        .unwrap();
    assert_eq!(reg_count, 2);

    // Remove flows through PushQueue detach.
    let mut moved_repo = repo.clone();
    moved_repo.repo_path = relabeled.clone();
    let EnqueueOutcome::Inserted { id } = fu16_enqueue_detach(&storage, &moved_repo, Some("admin")).await else {
        panic!("detach after relabel must insert");
    };
    assert!(matches!(fu16_execute(&storage, id).await, ExecuteOutcome::Done { .. }));
    assert_eq!(mono.publication_sequence(&relabeled).await.unwrap(), 2);
}

#[tokio::test]
async fn pub_08_release_tag_api_publishes_and_keeps_ordinary_tags_isolated() {
    use crate::ceres::api_service::{ApiHandler, mono_api_service::MonoApiService};
    let (_temp, storage, tip, path) = native_fixture().await;
    let mono = storage.mono_storage();
    let api = MonoApiService {
        storage: storage.clone(),
        git_object_cache: Arc::new(crate::ceres::api_service::cache::GitObjectCache {
            connection: crate::jupiter::tests::test_redis_manager().await,
            prefix: String::new(),
        }),
    };

    // 1. Ordinary lightweight tag does not advance served namespace or publish receipts.
    api.create_tag(Some(path.clone()), "wip-light".into(), Some(tip.id.to_string()), None, None, None)
        .await
        .unwrap();
    assert_eq!(count_receipts(&storage).await, (0, 0, 0));
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 0);
    assert_eq!(mono.publication_sequence("/").await.unwrap(), 0);
    api.delete_tag(Some(path.clone()), "wip-light".into()).await.unwrap();

    // 2. Immutable release tag publishes deterministically in /releases/<path> without moving branch seq.
    let info = api
        .create_tag(
            Some(path.clone()),
            "v1.2.3".into(),
            Some(tip.id.to_string()),
            Some("Release Bot".into()),
            Some("rel@example.com".into()),
            Some("Release v1.2.3".into()),
        )
        .await
        .unwrap();
    assert_eq!(info.object_id, tip.id.to_string());
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 0);
    let rel_ns = crate::ceres::model::tag::release_tag_namespace(&path);
    assert_eq!(mono.publication_sequence(&rel_ns).await.unwrap(), 1);

    // 3. Mutating target commit or deleting published immutable release tag fails with [code:409].
    let other_commit = git_internal::internal::object::commit::Commit::from_tree_id(
        tip.tree_id,
        vec![tip.id],
        "other target",
    );
    mono.save_mega_commits(vec![other_commit.clone()], None).await.unwrap();
    let mutate_err = api
        .create_tag(
            Some(path.clone()),
            "v1.2.3".into(),
            Some(other_commit.id.to_string()),
            None,
            None,
            None,
        )
        .await
        .unwrap_err()
        .to_string();
    assert!(mutate_err.contains("[code:409]"), "{mutate_err}");
    let del_err = api.delete_tag(Some(path.clone()), "v1.2.3".into()).await.unwrap_err().to_string();
    assert!(del_err.contains("[code:409]"), "{del_err}");
}

#[tokio::test]
async fn pub_09_admin_cedar_and_backfill_bypass_guards() {
    use crate::ceres::api_service::{
        admin_bootstrap::BootstrapError,
        cedar_acl_ops::{AclError, AclMutation},
        mono_api_service::MonoApiService,
    };

    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let api = MonoApiService {
        storage: storage.clone(),
        git_object_cache: Arc::new(crate::ceres::api_service::cache::GitObjectCache {
            connection: crate::jupiter::tests::test_redis_manager().await,
            prefix: String::new(),
        }),
    };

    let root_before = mono.get_main_ref("/").await.unwrap().unwrap();
    let boot_err = api.bootstrap_root_admin("fs_admin").await.unwrap_err();
    assert!(matches!(boot_err, BootstrapError::PublicationBypassBlocked(_)), "{boot_err:?}");

    let acl_err = api
        .mutate_cedar_acl("fs_admin", None, AclMutation::RemoveAdmin("nobody".into()))
        .await
        .unwrap_err();
    assert!(matches!(acl_err, AclError::Conflict(_)), "{acl_err:?}");

    let backfill_err = mono
        .backfill_tombstones_best_effort(&[(
            "/deleted".into(),
            MEGA_BRANCH_NAME.into(),
            "a".repeat(40),
            "b".repeat(40),
        )])
        .await
        .unwrap_err()
        .to_string();
    assert!(backfill_err.contains("MST2_BACKFILL_BYPASS_BLOCKED"), "{backfill_err}");
    assert_eq!(mono.get_main_ref("/").await.unwrap().unwrap(), root_before);
    assert_eq!(count_receipts(&storage).await, (0, 0, 0));

    // Seed an empty-admin `.mega_cedar.json` under `/` so paused maintenance-epoch bootstrap can succeed cleanly.
    let cedar_json =
        crate::contract::policy::entitystore::generate_entity(&[], "/").unwrap();
    let acl_blob = git_internal::internal::object::blob::Blob::from_content(&cedar_json);
    let acl_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![
        wh03_blob_item(".mega_cedar.json", &acl_blob.id.to_string()),
    ])
    .unwrap();
    let acl_root = git_internal::internal::object::commit::Commit::from_tree_id(
        acl_tree.id,
        vec![],
        "cedar root",
    );
    storage
        .git_service
        .save_object_from_raw(Bytes::from(cedar_json.into_bytes()))
        .await
        .unwrap();
    mono.save_mega_trees(vec![acl_tree.clone()], acl_root.id, None).await.unwrap();
    mono.save_mega_commits(vec![acl_root.clone()], None).await.unwrap();
    {
        let txn = mono.get_connection().begin().await.unwrap();
        let cur = mono.get_main_ref_in_txn("/", &txn).await.unwrap().unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            mono.get_connection().get_database_backend(),
            "UPDATE mega_refs SET ref_commit_hash=$1, ref_tree_hash=$2 WHERE id=$3",
            [acl_root.id.to_string().into(), acl_tree.id.to_string().into(), cur.id.into()],
        )).await.unwrap();
        txn.execute_raw(Statement::from_sql_and_values(
            mono.get_connection().get_database_backend(),
            "UPDATE mst2_native_head SET root_commit=$1, root_tree=$2 WHERE namespace='/'",
            [acl_root.id.to_string().into(), acl_tree.id.to_string().into()],
        )).await.unwrap();
        txn.commit().await.unwrap();
    }
    storage.push_queue_service.push_queue_storage.set_control_flags(Some(true), None, None).await.unwrap();
    let boot_ok = api.bootstrap_root_admin_with_maintenance("fs_real_admin", Some(1)).await.unwrap();
    assert!(boot_ok.bootstrapped);
    assert_eq!(count_receipts(&storage).await, (1, 1, 1));
    assert_eq!(mono.publication_sequence("/").await.unwrap(), 1);
}

#[tokio::test]
async fn pub_10_cas_conflict_and_concurrent_writers_one_winner() {
    let (_temp, storage, _tip, _path) = native_fixture().await;
    let mono = storage.mono_storage();
    let imp_a = format!("/third-party/pub10-a-{}", uuid::Uuid::new_v4().simple());
    let (repo_a, c_a) = fu16_register(&storage, &imp_a).await;
    let b_blob = git_internal::internal::object::blob::Blob::from_content("pub10 conflict");
    let b_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![
        wh03_blob_item("CONFLICT.md", &b_blob.id.to_string()),
    ])
    .unwrap();
    let b_commit = git_internal::internal::object::commit::Commit::from_tree_id(
        b_tree.id,
        vec![],
        "pub10 conflict commit",
    );
    let c_b = b_commit.id.to_string();
    storage
        .import_service
        .save_entry(
            repo_a.repo_id,
            &imp_a,
            vec![
                git_internal::internal::metadata::MetaAttached {
                    inner: git_internal::internal::pack::entry::Entry::from(b_blob),
                    meta: git_internal::internal::metadata::EntryMeta::default(),
                },
                git_internal::internal::metadata::MetaAttached {
                    inner: git_internal::internal::pack::entry::Entry::from(b_tree),
                    meta: git_internal::internal::metadata::EntryMeta::default(),
                },
                git_internal::internal::metadata::MetaAttached {
                    inner: git_internal::internal::pack::entry::Entry::from(b_commit),
                    meta: git_internal::internal::metadata::EntryMeta::default(),
                },
            ],
        )
        .await
        .unwrap();

    let cache = Arc::new(crate::ceres::api_service::cache::GitObjectCache {
        connection: crate::jupiter::tests::test_redis_manager().await,
        prefix: String::new(),
    });
    let payload_a = AttachPayload {
        op: AttachOp::Attach,
        repo_id: repo_a.repo_id,
        repo_path: imp_a.clone(),
        commands: vec![fu12_cmd("refs/heads/main", "Create", ZERO_ID, &c_a)],
    };
    let payload_b = AttachPayload {
        op: AttachOp::Attach,
        repo_id: repo_a.repo_id,
        repo_path: imp_a.clone(),
        commands: vec![fu12_cmd("refs/heads/main", "Create", ZERO_ID, &c_b)],
    };
    let root = mono.get_main_ref("/").await.unwrap().unwrap();
    let EnqueueOutcome::Inserted { id: id_a } = storage.push_queue_service.enqueue(EnqueueRequest {
        kind: PushQueueKindEnum::Attach,
        operation_id: attach_operation_id(&repo_a.repo_id.to_string(), &payload_a.normalize_fingerprint_input()),
        path: imp_a.clone(),
        old_id: root.ref_commit_hash.clone(),
        new_id: c_a.clone(),
        requester: None,
        payload: serde_json::to_value(&payload_a).unwrap(),
        ref_name: None,
        is_delete: false,
    }).await.unwrap() else { panic!("insert a"); };
    assert_eq!(storage.push_queue_service.storage().claim_for_execution(id_a).await.unwrap(), ClaimOutcome::Claimed);
    let ctx_a = AttachExecContext { storage: storage.clone(), git_object_cache: cache.clone() };
    assert!(matches!(
        storage.push_queue_service.execute_b3(ExecuteRequest { id: id_a, ..Default::default() }, Some(&ctx_a), None, None).await.unwrap(),
        ExecuteOutcome::Done { .. }
    ));
    let receipts_after_a = count_receipts(&storage).await;
    let head_after_a = mst2_native_head::Entity::find_by_id("/").one(mono.get_connection()).await.unwrap().unwrap();

    // Conflicting second attach for the same Create ZERO_ID -> c_b on repo_a fails without advancing refs or receipts.
    let EnqueueOutcome::Inserted { id: id_b } = storage.push_queue_service.enqueue(EnqueueRequest {
        kind: PushQueueKindEnum::Attach,
        operation_id: attach_operation_id(&repo_a.repo_id.to_string(), &payload_b.normalize_fingerprint_input()),
        path: imp_a.clone(),
        old_id: root.ref_commit_hash.clone(),
        new_id: c_b.clone(),
        requester: None,
        payload: serde_json::to_value(&payload_b).unwrap(),
        ref_name: None,
        is_delete: false,
    }).await.unwrap() else { panic!("insert b"); };
    assert_eq!(storage.push_queue_service.storage().claim_for_execution(id_b).await.unwrap(), ClaimOutcome::Claimed);
    let ctx_b = AttachExecContext { storage: storage.clone(), git_object_cache: cache.clone() };
    let out_b = storage.push_queue_service.execute_b3(ExecuteRequest { id: id_b, ..Default::default() }, Some(&ctx_b), None, None).await.unwrap();
    assert!(
        matches!(out_b, ExecuteOutcome::Failed { id, .. } if id == id_b),
        "conflicting attach must fail closed: {out_b:?}"
    );
    assert_eq!(count_receipts(&storage).await, receipts_after_a);
    assert_eq!(mst2_native_head::Entity::find_by_id("/").one(mono.get_connection()).await.unwrap().unwrap(), head_after_a);

    // Now test concurrent tag CAS race on the same import ref via receive-pack:
    let ir = crate::ceres::pack::import_repo::ImportRepo {
        storage: storage.clone(),
        repo: repo_a.clone(),
        command_list: std::sync::Mutex::new(Vec::new()),
        git_object_cache: cache,
        receive_pack_extra_timings_ms: std::sync::Mutex::new(Vec::new()),
    };
    use crate::ceres::pack::RepoHandler;
    use crate::ceres::protocol::import_refs::RefCommand;
    let c_win = RefCommand::new(ZERO_ID.to_owned(), c_a.clone(), "refs/tags/race".into());
    let c_lose = RefCommand::new(ZERO_ID.to_owned(), "9".repeat(40), "refs/tags/race".into());
    let b = Arc::new(tokio::sync::Barrier::new(2));
    let ir2 = crate::ceres::pack::import_repo::ImportRepo {
        storage: storage.clone(),
        repo: repo_a.clone(),
        command_list: std::sync::Mutex::new(Vec::new()),
        git_object_cache: ir.git_object_cache.clone(),
        receive_pack_extra_timings_ms: std::sync::Mutex::new(Vec::new()),
    };
    let (r1, r2) = tokio::join!(
        {
            let b = b.clone();
            async move { b.wait().await; ir.update_refs(&c_win).await }
        },
        {
            let b = b.clone();
            async move { b.wait().await; ir2.update_refs(&c_lose).await }
        }
    );
    assert!(r1.is_ok() ^ r2.is_ok(), "exactly one concurrent tag writer wins: r1={r1:?}, r2={r2:?}");
    let race_prefix = format!("mst2:import-tag:{}:refs/tags/race:", repo_a.repo_id);
    assert_eq!(count_receipts_for_op_prefix(&storage, &race_prefix).await, (1, 1));
}

#[tokio::test]
async fn pub_11_idempotent_replay_across_every_wired_writer() {
    use crate::ceres::api_service::{ApiHandler, mono_api_service::MonoApiService};
    let (_temp, storage, tip, path) = native_fixture().await;
    let mono = storage.mono_storage();
    let cache = Arc::new(crate::ceres::api_service::cache::GitObjectCache {
        connection: crate::jupiter::tests::test_redis_manager().await,
        prefix: String::new(),
    });

    // 1. Merge replay (same cl_link):
    let cl_link = format!("CL-PUB11-{}", uuid::Uuid::new_v4().simple());
    let new_blob = storage.git_service.save_object_from_raw(Bytes::from_static(b"pub11")).await.unwrap();
    let cl_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![
        wh03_blob_item("pub11.txt", &new_blob),
    ]).unwrap();
    let cl_tip = git_internal::internal::object::commit::Commit::from_tree_id(cl_tree.id, vec![tip.id], "pub11 cl");
    mono.save_mega_trees(vec![cl_tree], cl_tip.id, None).await.unwrap();
    mono.save_mega_commits(vec![cl_tip.clone()], None).await.unwrap();
    let cl = storage.cl_storage().new_cl_model(&path, &cl_link, "pub11", MEGA_BRANCH_NAME, &tip.id.to_string(), &cl_tip.id.to_string(), "alice").await.unwrap();
    let merge_req = EnqueueRequest {
        kind: PushQueueKindEnum::Merge,
        operation_id: merge_operation_id(&cl_link),
        path: path.clone(),
        old_id: tip.id.to_string(),
        new_id: cl_tip.id.to_string(),
        requester: Some("alice".into()),
        payload: json!({"cl_link": cl_link, "authz_principal": "alice", "execution_actor": "alice", "expected_head_revision": cl.head_revision}),
        ref_name: None,
        is_delete: false,
    };
    let EnqueueOutcome::Inserted { id: m_id } = storage.push_queue_service.enqueue(merge_req.clone()).await.unwrap() else { panic!(); };
    assert_eq!(storage.push_queue_service.storage().claim_for_execution(m_id).await.unwrap(), ClaimOutcome::Claimed);
    let mctx = MergeExecContext { storage: storage.clone(), git_object_cache: cache.clone(), abort_before_cl_status: false, pause_after_apply: Duration::ZERO, pause_after_apply_barrier: None };
    let ExecuteOutcome::Done { landed_commit_id: first_landed, .. } = storage.push_queue_service.execute_b3(ExecuteRequest { id: m_id, ..Default::default() }, None, Some(&mctx), None).await.unwrap() else { panic!(); };
    let replay_merge = storage.push_queue_service.enqueue(merge_req).await.unwrap();
    assert_eq!(replay_merge, EnqueueOutcome::Replay { id: m_id, landed_commit_id: Some(first_landed.clone()) });
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 1);
    assert_eq!(count_receipts_for_op_prefix(&storage, &format!("mst2:trunk-queue:{m_id}")).await, (1, 1));

    // 2. Attach + Detach replay:
    let imp_path = format!("/third-party/pub11-{}", uuid::Uuid::new_v4().simple());
    let (repo, c1) = fu16_register(&storage, &imp_path).await;
    // Replay register_import_repo with same Repo ID:
    storage.git_db_storage().register_import_repo(repo.clone().into()).await.unwrap();
    assert_eq!(count_receipts_for_op_prefix(&storage, &format!("mst2:import-registry:register:{}", repo.repo_id)).await, (1, 1));

    let att_payload = AttachPayload { op: AttachOp::Attach, repo_id: repo.repo_id, repo_path: imp_path.clone(), commands: vec![fu12_cmd("refs/heads/main", "Create", ZERO_ID, &c1)] };
    let root_now = mono.get_main_ref("/").await.unwrap().unwrap();
    let att_req = EnqueueRequest {
        kind: PushQueueKindEnum::Attach,
        operation_id: attach_operation_id(&repo.repo_id.to_string(), &att_payload.normalize_fingerprint_input()),
        path: imp_path.clone(),
        old_id: root_now.ref_commit_hash.clone(),
        new_id: c1.clone(),
        requester: None,
        payload: serde_json::to_value(&att_payload).unwrap(),
        ref_name: None,
        is_delete: false,
    };
    let EnqueueOutcome::Inserted { id: a_id } = storage.push_queue_service.enqueue(att_req.clone()).await.unwrap() else { panic!(); };
    assert_eq!(storage.push_queue_service.storage().claim_for_execution(a_id).await.unwrap(), ClaimOutcome::Claimed);
    let actx = AttachExecContext { storage: storage.clone(), git_object_cache: cache.clone() };
    let ExecuteOutcome::Done { landed_commit_id: a_landed, .. } = storage.push_queue_service.execute_b3(ExecuteRequest { id: a_id, ..Default::default() }, Some(&actx), None, None).await.unwrap() else { panic!(); };
    assert_eq!(storage.push_queue_service.enqueue(att_req).await.unwrap(), EnqueueOutcome::Replay { id: a_id, landed_commit_id: Some(a_landed) });
    assert_eq!(count_receipts_for_op_prefix(&storage, &format!("mst2:trunk-queue:{a_id}")).await, (1, 1));

    // 3. ImportRepo tag receive-pack replay:
    let ir = crate::ceres::pack::import_repo::ImportRepo {
        storage: storage.clone(),
        repo: repo.clone(),
        command_list: std::sync::Mutex::new(Vec::new()),
        git_object_cache: cache.clone(),
        receive_pack_extra_timings_ms: std::sync::Mutex::new(Vec::new()),
    };
    use crate::ceres::pack::RepoHandler;
    use crate::ceres::protocol::import_refs::RefCommand;
    let tag_cmd = RefCommand::new(ZERO_ID.to_owned(), c1.clone(), "refs/tags/replay-tag".into());
    ir.update_refs(&tag_cmd).await.unwrap();
    ir.update_refs(&tag_cmd).await.unwrap();
    let itag_prefix = format!("mst2:import-tag:{}:refs/tags/replay-tag:", repo.repo_id);
    assert_eq!(count_receipts_for_op_prefix(&storage, &itag_prefix).await, (1, 1));

    // 4. Immutable release tag API replay (same tag_name + target_oid):
    let api = MonoApiService { storage: storage.clone(), git_object_cache: cache };
    let t1 = api.create_tag(Some(path.clone()), "v2.0.0".into(), Some(tip.id.to_string()), None, None, None).await.unwrap();
    let t2 = api.create_tag(Some(path.clone()), "v2.0.0".into(), Some(tip.id.to_string()), None, None, None).await.unwrap();
    assert_eq!(t1.object_id, t2.object_id);
    let rtag_prefix = crate::ceres::model::tag::release_tag_operation_id(&path, "v2.0.0", &tip.id.to_string());
    assert_eq!(count_receipts_for_op_prefix(&storage, &rtag_prefix).await, (1, 1));
    assert_eq!(mono.publication_sequence(&crate::ceres::model::tag::release_tag_namespace(&path)).await.unwrap(), 1);

    // 5. Import registry relabel replay (same repo and target path):
    let relabel_path = format!("/third-party/pub11-relabel-{}", uuid::Uuid::new_v4().simple());
    let (relabel_repo, _) = fu16_register(&storage, &relabel_path).await;
    let relabeled = format!("{relabel_path}-renamed");
    for _ in 0..2 {
        storage.git_db_storage().relabel_git_repo_path(relabel_repo.repo_id, &relabeled).await.unwrap();
    }
    let relabel_prefix = format!("mst2:import-registry:relabel:{}:", relabel_repo.repo_id);
    assert_eq!(count_receipts_for_op_prefix(&storage, &relabel_prefix).await, (1, 1));
    assert_eq!(mono.publication_sequence(&relabeled).await.unwrap(), 1);

    // 6. Detach replay (same repo and path), after the tag steps that still need the mount:
    let seq_before_detach = mono.publication_sequence(&imp_path).await.unwrap();
    let EnqueueOutcome::Inserted { id: d_id } = fu16_enqueue_detach(&storage, &repo, Some("alice")).await else { panic!("detach must insert"); };
    assert!(matches!(fu16_execute(&storage, d_id).await, ExecuteOutcome::Done { .. }));
    let replay_detach = fu16_enqueue_detach(&storage, &repo, Some("alice")).await;
    assert!(matches!(replay_detach, EnqueueOutcome::Replay { id, .. } if id == d_id), "{replay_detach:?}");
    assert_eq!(count_receipts_for_op_prefix(&storage, &format!("mst2:trunk-queue:{d_id}")).await, (1, 1));
    assert_eq!(mono.publication_sequence(&imp_path).await.unwrap(), seq_before_detach + 1);
}

#[tokio::test]
async fn pub_12_crash_failure_atomicity_leaves_zero_receipts_and_outbox() {
    let (_temp, storage, tip, path) = native_fixture().await;
    let mono = storage.mono_storage();
    let head_before = mst2_native_head::Entity::find_by_id("/").one(mono.get_connection()).await.unwrap().unwrap();
    let root_before = mono.get_main_ref("/").await.unwrap().unwrap();

    // 1. Merge failure between object/apply write and DB commit (`abort_before_cl_status = true`):
    let cl_link = format!("CL-PUB12-{}", uuid::Uuid::new_v4().simple());
    let new_blob = storage.git_service.save_object_from_raw(Bytes::from_static(b"pub12 abort")).await.unwrap();
    let cl_tree = git_internal::internal::object::tree::Tree::from_tree_items(vec![wh03_blob_item("abort.txt", &new_blob)]).unwrap();
    let cl_tip = git_internal::internal::object::commit::Commit::from_tree_id(cl_tree.id, vec![tip.id], "pub12 abort");
    mono.save_mega_trees(vec![cl_tree], cl_tip.id, None).await.unwrap();
    mono.save_mega_commits(vec![cl_tip.clone()], None).await.unwrap();
    let cl = storage.cl_storage().new_cl_model(&path, &cl_link, "pub12", MEGA_BRANCH_NAME, &tip.id.to_string(), &cl_tip.id.to_string(), "alice").await.unwrap();
    let EnqueueOutcome::Inserted { id } = storage.push_queue_service.enqueue(EnqueueRequest {
        kind: PushQueueKindEnum::Merge,
        operation_id: merge_operation_id(&cl_link),
        path: path.clone(),
        old_id: tip.id.to_string(),
        new_id: cl_tip.id.to_string(),
        requester: Some("alice".into()),
        payload: json!({"cl_link": cl_link, "authz_principal": "alice", "execution_actor": "alice", "expected_head_revision": cl.head_revision}),
        ref_name: None,
        is_delete: false,
    }).await.unwrap() else { panic!(); };
    assert_eq!(storage.push_queue_service.storage().claim_for_execution(id).await.unwrap(), ClaimOutcome::Claimed);
    let mctx = MergeExecContext {
        storage: storage.clone(),
        git_object_cache: Arc::new(crate::ceres::api_service::cache::GitObjectCache {
            connection: crate::jupiter::tests::test_redis_manager().await,
            prefix: String::new(),
        }),
        abort_before_cl_status: true,
        pause_after_apply: Duration::ZERO,
        pause_after_apply_barrier: None,
    };
    let res = storage.push_queue_service.execute_b3(ExecuteRequest { id, ..Default::default() }, None, Some(&mctx), None).await;
    assert!(
        matches!(
            res,
            Ok(ExecuteOutcome::Failed { ref failure, ref message, .. })
                if failure == "MergeFailure" && message.contains("test abort before CL status write")
        ),
        "aborted merge must fail atomically: {res:?}"
    );
    assert_eq!(count_receipts(&storage).await, (0, 0, 0));
    assert_eq!(mono.publication_sequence(&path).await.unwrap(), 0);
    assert_eq!(mono.get_main_ref("/").await.unwrap().unwrap(), root_before);
    assert_eq!(mst2_native_head::Entity::find_by_id("/").one(mono.get_connection()).await.unwrap().unwrap(), head_before);
}
