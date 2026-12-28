//! Persist logical transcript fragments. Identical content in one stream and
//! index version keeps a single row; membership is recorded separately.

use std::collections::HashSet;

use sea_orm::{ConnectionTrait, DbBackend, Statement};

use crate::{ceres::traces::fragments::TextFragment, common::errors::MegaError};

pub(crate) const FRAGMENT_BATCH: usize = 32;

pub async fn store_fragments(
    txn: &impl ConnectionTrait,
    stream_id: &str,
    checkpoint_id: &str,
    resource_id: &str,
    index_version: i64,
    fragments: &[TextFragment],
) -> Result<(), MegaError> {
    if index_version < 1 {
        return Err(MegaError::Other(
            "trace fragment index version must be positive".into(),
        ));
    }
    // Transmit only digests for the unchanged prefix. The unique keys also
    // arbitrate a concurrent search-index rebuild in another transaction.
    for batch in fragments.chunks(FRAGMENT_BATCH) {
        let digests: Vec<String> = batch.iter().map(|f| f.content_digest.clone()).collect();
        let rows = txn
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT content_digest FROM trace_fragment WHERE stream_id=$1 AND index_version=$2
              AND content_digest=ANY($3::text[])",
                [
                    stream_id.into(),
                    index_version.into(),
                    digests.clone().into(),
                ],
            ))
            .await?;
        let mut seen = HashSet::<String>::with_capacity(batch.len());
        for row in rows {
            seen.insert(row.try_get("", "content_digest")?);
        }
        let mut fresh = vec![];
        let mut bodies = vec![];
        let mut folds = vec![];
        for fragment in batch {
            if seen.insert(fragment.content_digest.clone()) {
                fresh.push(fragment.content_digest.clone());
                bodies.push(fragment.body.clone());
                folds.push(fragment.ascii_fold.clone());
            }
        }
        if !fresh.is_empty() {
            txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
                "INSERT INTO trace_fragment(id,stream_id,content_digest,index_version,body,ascii_fold)
                 SELECT gen_random_uuid()::text,$1,digest,$2,body,fold
                 FROM unnest($3::text[],$4::text[],$5::text[]) AS batch(digest,body,fold)
                 ORDER BY digest ON CONFLICT (stream_id,content_digest,index_version) DO NOTHING",
                [stream_id.into(),index_version.into(),fresh.into(),bodies.into(),folds.into()])).await?;
        }
        // The same fragment may occur at multiple offsets or in a later
        // batch. Keep its first occurrence, also filling pre-migration links.
        let starts: Vec<i64> = batch.iter().map(|f| f.byte_start as i64).collect();
        txn.execute_raw(Statement::from_sql_and_values(DbBackend::Postgres,
            "INSERT INTO trace_fragment_membership AS m(id,fragment_id,stream_id,checkpoint_id,resource_id,byte_start)
             SELECT gen_random_uuid()::text,f.id,f.stream_id,$4,$5,b.first_byte FROM trace_fragment f
             JOIN (SELECT digest,min(pos) AS first_byte
                   FROM unnest($3::text[],$6::bigint[]) AS input(digest,pos) GROUP BY digest) b
               ON b.digest=f.content_digest
             WHERE f.stream_id=$1 AND f.index_version=$2
             ORDER BY f.id ON CONFLICT (fragment_id,checkpoint_id,resource_id)
             DO UPDATE SET byte_start=EXCLUDED.byte_start
             WHERE m.byte_start IS NULL OR m.byte_start>EXCLUDED.byte_start",
            [stream_id.into(),index_version.into(),digests.into(),checkpoint_id.into(),resource_id.into(),starts.into()])).await?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use chrono::Utc;
    use sea_orm::{ActiveModelTrait, ColumnTrait, EntityTrait, QueryFilter, Set, TransactionTrait};
    use uuid::Uuid;

    use super::*;
    use crate::{
        callisto::{
            trace_checkpoint,
            trace_fragment::{self, membership},
            trace_principal, trace_resource, trace_stream, trace_target,
        },
        ceres::traces::fragments::TextFragment,
        jupiter::{migration::apply_migrations, tests::test_db_connection},
    };

    async fn resource(db: &sea_orm::DatabaseConnection) -> (String, String, String) {
        let now = Utc::now().fixed_offset();
        let principal = trace_principal::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        let target_id = Uuid::new_v4().to_string();
        trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target_id}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        let stream_id = trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal.id),
            target_id: Set(target_id),
            source_repo_id: Set("fragment-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap()
        .id;
        let checkpoint_id = Uuid::new_v4().to_string();
        trace_checkpoint::ActiveModel {
            id: Set(checkpoint_id.clone()),
            stream_id: Set(stream_id.clone()),
            checkpoint_key: Set(Uuid::new_v4().to_string()),
            original_tree: Set("a".repeat(40)),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        let resource_id = Uuid::new_v4().to_string();
        trace_resource::ActiveModel {
            id: Set(resource_id.clone()),
            stream_id: Set(stream_id.clone()),
            checkpoint_id: Set(checkpoint_id.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(1),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        (stream_id, checkpoint_id, resource_id)
    }

    fn piece(body: &str) -> TextFragment {
        crate::ceres::traces::fragments::split_utf8(body.as_bytes())
            .unwrap()
            .into_iter()
            .next()
            .unwrap()
    }

    async fn database() -> (tempfile::TempDir, sea_orm::DatabaseConnection) {
        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        (directory, db)
    }

    #[tokio::test]
    async fn fragment_membership_replay_fills_the_earliest_offset() {
        let (_dir, db) = database().await;
        let (stream, checkpoint, resource) = resource(&db).await;
        let mut pieces = vec![piece("echo"); FRAGMENT_BATCH + 1];
        for (i, fragment) in pieces.iter_mut().enumerate() {
            fragment.byte_start = 12 + i * 4;
        }
        let txn = db.begin().await.unwrap();
        for round in 0..2 {
            if round == 1 {
                txn.execute_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "UPDATE trace_fragment_membership SET byte_start=NULL WHERE stream_id=$1",
                    [stream.clone().into()],
                ))
                .await
                .unwrap();
            }
            store_fragments(&txn, &stream, &checkpoint, &resource, 1, &pieces)
                .await
                .unwrap();
            let row = txn
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "SELECT byte_start FROM trace_fragment_membership WHERE stream_id=$1",
                    [stream.clone().into()],
                ))
                .await
                .unwrap()
                .unwrap();
            assert_eq!(row.try_get::<i64>("", "byte_start").unwrap(), 12);
        }
        txn.rollback().await.unwrap();
    }

    #[tokio::test]
    async fn fragment_membership_dedup_shares_one_digest_row() {
        let (_dir, db) = database().await;
        let (stream, checkpoint_a, resource_a) = resource(&db).await;
        let now = Utc::now().fixed_offset();
        let checkpoint_b = Uuid::new_v4().to_string();
        trace_checkpoint::ActiveModel {
            id: Set(checkpoint_b.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_key: Set("dedup-b".to_owned()),
            original_tree: Set("b".repeat(40)),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let resource_b = Uuid::new_v4().to_string();
        trace_resource::ActiveModel {
            id: Set(resource_b.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_id: Set(checkpoint_b.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(1),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let fragment = piece("same-bytes");
        let txn = db.begin().await.unwrap();
        store_fragments(
            &txn,
            &stream,
            &checkpoint_a,
            &resource_a,
            1,
            std::slice::from_ref(&fragment),
        )
        .await
        .unwrap();
        store_fragments(&txn, &stream, &checkpoint_b, &resource_b, 1, &[fragment])
            .await
            .unwrap();
        txn.commit().await.unwrap();
        let rows = trace_fragment::Entity::find()
            .filter(trace_fragment::Column::StreamId.eq(stream))
            .all(&db)
            .await
            .unwrap();
        assert_eq!(rows.len(), 1, "one stream and version keeps one digest row");
    }

    #[tokio::test]
    async fn fragment_membership_keeps_every_checkpoint_and_resource() {
        let (_dir, db) = database().await;
        let (stream, checkpoint_a, resource_a) = resource(&db).await;
        let checkpoint_b = Uuid::new_v4().to_string();
        let now = Utc::now().fixed_offset();
        trace_checkpoint::ActiveModel {
            id: Set(checkpoint_b.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_key: Set("second".to_owned()),
            original_tree: Set("b".repeat(40)),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let resource_b = Uuid::new_v4().to_string();
        trace_resource::ActiveModel {
            id: Set(resource_b.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_id: Set(checkpoint_b.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(1),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let fragment = piece("same-bytes");
        let txn = db.begin().await.unwrap();
        store_fragments(
            &txn,
            &stream,
            &checkpoint_a,
            &resource_a,
            1,
            std::slice::from_ref(&fragment),
        )
        .await
        .unwrap();
        store_fragments(&txn, &stream, &checkpoint_b, &resource_b, 1, &[fragment])
            .await
            .unwrap();
        txn.commit().await.unwrap();
        let links = membership::Entity::find()
            .filter(membership::Column::StreamId.eq(stream))
            .all(&db)
            .await
            .unwrap();
        assert_eq!(links.len(), 2);
        assert!(
            links
                .iter()
                .any(|link| link.checkpoint_id == checkpoint_a && link.resource_id == resource_a)
        );
        assert!(
            links
                .iter()
                .any(|link| link.checkpoint_id == checkpoint_b && link.resource_id == resource_b)
        );
    }
}
