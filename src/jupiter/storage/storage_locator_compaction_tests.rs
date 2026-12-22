//! Spec 10 §4 locator compaction against PostgreSQL (issue #17).
use sea_orm::DatabaseConnection;
use sea_orm_migration::MigratorTrait;

use super::*;
use crate::jupiter::{
    migration::Migrator, storage::fixed_projection::ProjectionDb, tests::test_db_connection,
};

fn page(fill: u8) -> Vec<u8> {
    vec![fill; 48]
}

/// Two MTP2 pages packed in one segment, as `ProjectionDb::install` stores them.
async fn fixture() -> (DatabaseConnection, ProjectionDb, [u8; 32], [u8; 32]) {
    let temp = tempfile::TempDir::new().unwrap();
    let db = test_db_connection(temp.path()).await;
    Migrator::up(&db, None).await.unwrap();
    let (a, b) = (page(1), page(2));
    let (ida, idb) = (
        mst2_codec::metapage::page_id(&a),
        mst2_codec::metapage::page_id(&b),
    );
    let payload = [a.clone(), b.clone()].concat();
    let key = hex::encode(Sha256::digest(&payload));
    db.execute_raw(sea_orm::Statement::from_sql_and_values(
        sea_orm::DbBackend::Postgres,
        "INSERT INTO mst2_projection_segment(key, payload) VALUES ($1, $2);",
        [key.clone().into(), payload.into()],
    ))
    .await
    .unwrap();
    for (id, offset) in [(ida, 0i64), (idb, 48)] {
        db.execute_raw(sea_orm::Statement::from_sql_and_values(
            sea_orm::DbBackend::Postgres,
            "INSERT INTO mst2_storage_locator(storage_domain, identity, kind, backend_id, key, byte_offset, length, generation, state)
             VALUES ('mtp2', $1, 'SEGMENT', 'postgres', $2, $3, 48, 1, 'VERIFIED')",
            [id.to_vec().into(), key.clone().into(), offset.into()],
        ))
        .await
        .unwrap();
    }
    let projection = ProjectionDb::for_connection(db.clone()).await.unwrap();
    (db, projection, ida, idb)
}

async fn scalar(db: &DatabaseConnection, sql: &str) -> i64 {
    db.query_one_raw(sea_orm::Statement::from_string(
        sea_orm::DbBackend::Postgres,
        sql,
    ))
    .await
    .unwrap()
    .unwrap()
    .try_get_by_index(0)
    .unwrap()
}

#[tokio::test]
async fn compaction_killed_between_write_and_bump_leaves_the_object_readable() {
    let (db, projection, ida, _) = fixture().await;
    let before = projection.page(ida).await.unwrap();
    // Stop right after writing, then right after verifying: both precede
    // the generation bump.
    for verify in [false, true] {
        let ids = projection.compaction_write(&[ida]).await.unwrap();
        assert_eq!(ids.len(), 1);
        if verify {
            projection.compaction_verify(&ids[0]).await.unwrap();
        }
        assert_eq!(
            scalar(&db, "SELECT count(*) FROM mst2_projection_segment").await,
            2,
            "the new location was written"
        );
        assert_eq!(projection.page(ida).await.unwrap(), before);
        // "Kill" the process: only the journal survives, and a fresh
        // instance recovers from it.
        let restarted = ProjectionDb::for_connection(db.clone()).await.unwrap();
        assert_eq!(
            restarted.compaction_recover().await.unwrap(),
            CompactionRecovery {
                aborted: 1,
                resumed: 0
            }
        );
        assert_eq!(restarted.page(ida).await.unwrap(), before);
        assert_eq!(
            scalar(
                &db,
                "SELECT max(generation) FROM mst2_storage_locator WHERE storage_domain='mtp2'"
            )
            .await,
            1
        );
        assert_eq!(
            scalar(&db, "SELECT count(*) FROM mst2_projection_segment").await,
            1,
            "the abandoned new copy is dropped"
        );
        assert!(restarted.compaction_bump(&ids[0]).await.is_err());
    }
    // An explicit abort is idempotent and also keeps the object readable.
    let ids = projection.compaction_write(&[ida]).await.unwrap();
    projection.compaction_abort(&ids[0]).await.unwrap();
    projection.compaction_abort(&ids[0]).await.unwrap();
    assert_eq!(projection.page(ida).await.unwrap(), before);
}

#[tokio::test]
async fn compaction_moves_pages_bumps_generations_and_deletes_the_drained_old_segment() {
    let (db, projection, ida, idb) = fixture().await;
    let (a, b) = (
        projection.page(ida).await.unwrap(),
        projection.page(idb).await.unwrap(),
    );
    assert!(projection.compact(&[ida]).await.unwrap().is_empty());
    assert_eq!(projection.page(ida).await.unwrap(), a);
    assert_eq!(
        scalar(
            &db,
            "SELECT generation FROM mst2_storage_locator WHERE kind='METADATA_PAGE'"
        )
        .await,
        2
    );
    // The old segment still holds page b, so it stays.
    assert_eq!(
        scalar(&db, "SELECT count(*) FROM mst2_projection_segment").await,
        2
    );
    assert_eq!(projection.page(idb).await.unwrap(), b);
    assert!(projection.compact(&[idb]).await.unwrap().is_empty());
    assert_eq!(projection.page(idb).await.unwrap(), b);
    assert_eq!(
        scalar(&db, "SELECT count(*) FROM mst2_projection_segment").await,
        2,
        "the shared old segment is deleted once nothing references it"
    );
    assert_eq!(
        scalar(
            &db,
            "SELECT count(*) FROM mst2_locator_compaction WHERE state='DELETED'"
        )
        .await,
        2
    );
    // A compaction whose locator moved underneath it loses its CAS cleanly.
    let ids = projection.compaction_write(&[ida, idb]).await.unwrap();
    for id in &ids {
        projection.compaction_verify(id).await.unwrap();
    }
    db.execute_raw(sea_orm::Statement::from_sql_and_values(
        sea_orm::DbBackend::Postgres,
        "UPDATE mst2_storage_locator SET generation = generation + 5 WHERE identity = $1",
        [ida.to_vec().into()],
    ))
    .await
    .unwrap();
    assert_eq!(
        projection.compaction_bump(&ids[0]).await.unwrap_err().code,
        SnapshotErrorCode::Conflict
    );
    assert_eq!(projection.page(ida).await.unwrap(), a);
    assert_eq!(projection.page(idb).await.unwrap(), b);
}
