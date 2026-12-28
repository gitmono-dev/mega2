//! Trusted writer API. Stage fixed sources first, then separately publish a
//! complete view by comparing the previous head. Reads never promote a view.
use mst2_codec::namespace::{NamespaceBinding, NamespaceView, SourceSnapshot};
use sea_orm::{ConnectionTrait, QueryResult, TransactionTrait};

use super::{
    Storage,
    fixed_projection::{ProjectionDb, Reader, db_error, id},
};
use crate::ceres::snapshot::{
    descriptor::{NamespaceReadiness, build_composite},
    error::{SnapshotError, SnapshotErrorCode},
    namespace::{
        NamespaceError,
        manifest::{canonical_view, protect_releases},
        projection::{self, Id, integrity},
    },
    runtime::{LeaseRenewed, SnapshotContext},
};

/// None denotes a native checkout. Import repository IDs are durable and
/// never looked up by mutable registry path or ref during snapshot reads.
pub struct NamespaceMount {
    pub binding: NamespaceBinding,
    pub repo_id: Option<i64>,
}

#[derive(Debug)]
pub struct Candidate {
    pub view_id: String,
    pub new_pages: usize,
    pub reused_subtrees: usize,
}

struct Attested {
    view: NamespaceView,
    root: Id,
    bindings: Vec<NamespaceBinding>,
    sequence: Option<i64>,
    readiness: NamespaceReadiness,
}

fn view_id(view: &NamespaceView) -> String {
    format!("sha256:{}", hex::encode(view.id()))
}

fn absent() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::ViewNotFound,
        "namespace view not published",
    )
}
fn conflict() -> SnapshotError {
    SnapshotError::new(SnapshotErrorCode::Conflict, "namespace head changed")
}
fn expired() -> SnapshotError {
    SnapshotError::new(SnapshotErrorCode::LeaseExpired, "namespace lease expired")
}

impl ProjectionDb {
    async fn attested<C: ConnectionTrait>(
        &self,
        conn: &C,
        instance: &str,
        row: QueryResult,
    ) -> Result<Attested, SnapshotError> {
        let raw: Vec<u8> = row.try_get("", "manifest").map_err(db_error)?;
        let view = NamespaceView::decode(&raw).map_err(integrity)?;
        let key: String = row.try_get("", "view_id").map_err(db_error)?;
        if view.instance_id() != instance
            || view_id(&view) != key
            || view.native().source_id() != instance
        {
            return Err(integrity("namespace manifest mismatch"));
        }
        let statement = self.sql(
            "SELECT binding_id, manifest FROM @.mst2_namespace_binding WHERE instance_id=$1
             AND view_id=$2",
            [instance.into(), key.into()],
        );
        let rows = conn.query_all_raw(statement).await.map_err(db_error)?;
        let mut bindings = Vec::with_capacity(rows.len());
        for r in rows {
            let bytes: Vec<u8> = r.try_get("", "manifest").map_err(db_error)?;
            let binding = NamespaceBinding::decode(&bytes).map_err(integrity)?;
            if id(&r, "binding_id")? != binding.id() {
                return Err(integrity("binding digest mismatch"));
            }
            bindings.push(binding);
        }
        let readiness = NamespaceReadiness {
            bindings: !bindings.is_empty()
                && canonical_view(instance, view.native().clone(), &bindings).map_err(integrity)?
                    == view,
            immutable_release: protect_releases(&[], &bindings).is_ok(),
        };
        if !readiness.bindings || !readiness.immutable_release {
            return Err(integrity("namespace binding attestation failed"));
        }
        Ok(Attested {
            view,
            root: id(&row, "directory_id")?,
            bindings,
            readiness,
            sequence: row.try_get("", "sequence").map_err(db_error)?,
        })
    }

    async fn select<C: ConnectionTrait>(
        &self,
        conn: &C,
        instance: &str,
        wanted: Option<&str>,
    ) -> Result<Option<Attested>, SnapshotError> {
        let statement = self.sql(
            "SELECT * FROM @.mst2_namespace_view WHERE instance_id=$1 AND (($2::text IS NULL
             AND sequence IS NOT NULL) OR view_id=$2) ORDER BY sequence DESC LIMIT 1",
            [instance.into(), wanted.map(str::to_owned).into()],
        );
        let row = conn.query_one_raw(statement).await.map_err(db_error)?;
        match row {
            Some(row) => self.attested(conn, instance, row).await.map(Some),
            None => Ok(None),
        }
    }
}

impl Storage {
    fn namespace_instance(&self) -> Result<String, SnapshotError> {
        self.config().mst2.instance_uuid.clone().ok_or_else(|| {
            SnapshotError::new(
                SnapshotErrorCode::SnapshotNotReady,
                "namespace instance missing",
            )
        })
    }

    /// Pin the current native root and a complete set of fixed imports and
    /// checkouts. Each binding's root must be reachable at its declared scope
    /// in its commit. The subpath is relative to that scoped root.
    ///
    /// Staging is idempotent and never selects a new default. Publish the
    /// returned view ID explicitly after inspecting its readiness.
    pub async fn stage_namespace(
        &self,
        mounts: Vec<NamespaceMount>,
    ) -> Result<Candidate, NamespaceError> {
        let instance = self.namespace_instance()?;
        if mounts.is_empty() || mounts.len() > 4096 {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                "a composite requires 1..4096 bindings",
            )
            .into());
        }
        let mono = self.mono_storage();
        let (commit, tree) = if self.config().mst2.publication_enabled {
            let head = mono
                .read_native_publication_head(&instance)
                .await
                .map_err(integrity)?;
            (head.root.commit, head.root.tree)
        } else {
            let head = mono
                .get_main_ref("/")
                .await
                .map_err(integrity)?
                .ok_or_else(absent)?;
            (head.ref_commit_hash, head.ref_tree_hash)
        };
        let pinned = mono
            .get_commit_by_hash(&commit)
            .await
            .map_err(integrity)?
            .ok_or_else(|| integrity("missing native commit"))?;
        if pinned.tree != tree {
            return Err(integrity("native commit does not attest its root tree").into());
        }
        let native = SourceSnapshot::new(instance.clone(), "/".into(), commit, tree.clone())
            .map_err(integrity)?;
        let bindings: Vec<_> = mounts.iter().map(|m| m.binding.clone()).collect();
        protect_releases(&[], &bindings)?;
        let view = canonical_view(&instance, native, &bindings)?;
        let key = view_id(&view);
        let db = ProjectionDb::open(self).await?;
        let mut inputs = Vec::new();
        for mount in mounts {
            let is_native = mount.binding.source().source_id() == instance;
            if is_native != mount.repo_id.is_none() || mount.repo_id.is_some_and(|r| r <= 0) {
                return Err(integrity("source registry identity mismatch").into());
            }
            inputs.push((mount.binding, mount.repo_id));
        }
        let (root, delta) = projection::build(&db, self, &tree, "/", &inputs).await?;
        let new_pages = db.install(&delta).await?;
        let txn = db.db.begin().await.map_err(db_error)?;
        db_txn_stage(&db, &txn, &view, root.id, &inputs).await?;
        let stored = db
            .select(&txn, &instance, Some(&key))
            .await?
            .ok_or_else(absent)?;
        if stored.root != root.id || stored.view != view {
            return Err(integrity("fixed namespace changed during staging").into());
        }
        txn.commit().await.map_err(db_error)?;
        Ok(Candidate {
            view_id: key,
            new_pages,
            reused_subtrees: delta.reused,
        })
    }

    /// Only this explicit writer operation can advance latest. None is the
    /// expected head for the first publication in the configured instance.
    pub async fn publish_namespace(
        &self,
        candidate: &str,
        expected: Option<&str>,
    ) -> Result<u64, NamespaceError> {
        let instance = self.namespace_instance()?;
        let db = ProjectionDb::open(self).await?;
        let txn = db.db.begin().await.map_err(db_error)?;
        txn.execute_raw(db.sql(
            "LOCK TABLE @.mst2_namespace_view IN SHARE ROW EXCLUSIVE MODE",
            [],
        ))
        .await
        .map_err(db_error)?;
        self.mono_storage()
            .check_writer_floor_in_txn(
                &txn,
                "@mst2/namespace-view",
                self.config().mst2.writer_epoch_i64(),
            )
            .await
            .map_err(|err| match err {
                super::mst2_publication_storage::PublicationReceiptError::Conflict(msg) => {
                    SnapshotError::new(SnapshotErrorCode::Conflict, msg)
                }
                other => db_error(other),
            })?;
        let old = db.select(&txn, &instance, None).await?;
        let previous = old.as_ref().map(|v| view_id(&v.view));
        if previous.as_deref() != expected {
            return Err(conflict().into());
        }
        let next = db
            .select(&txn, &instance, Some(candidate))
            .await?
            .ok_or_else(absent)?;
        if next.sequence.is_some() {
            return Err(conflict().into());
        }
        // Check the selected root inside the publication transaction, even
        // when the caller did not run the optional readiness query.
        let root = db.load_directory(&txn, next.root).await?;
        db.load_page(&txn, root.page).await?;
        if let Some(old) = &old {
            protect_releases(&old.bindings, &next.bindings)?;
        }
        let sequence = old
            .and_then(|v| v.sequence)
            .unwrap_or(0)
            .checked_add(1)
            .ok_or_else(conflict)?;
        let statement = db.sql(
            "UPDATE @.mst2_namespace_view SET sequence=$3 WHERE instance_id=$1 AND view_id=$2
             AND sequence IS NULL",
            [instance.into(), candidate.into(), sequence.into()],
        );
        let updated = txn.execute_raw(statement).await.map_err(db_error)?;
        if updated.rows_affected() != 1 {
            return Err(conflict().into());
        }
        txn.commit().await.map_err(db_error)?;
        Ok(sequence as u64)
    }

    pub async fn namespace_readiness(
        &self,
        key: &str,
    ) -> Result<NamespaceReadiness, SnapshotError> {
        let db = ProjectionDb::open(self).await?;
        let instance = self.namespace_instance()?;
        let mut selected = db
            .select(&db.db, &instance, Some(key))
            .await?
            .ok_or_else(absent)?;
        db.page(db.directory(selected.root).await?.page).await?;
        // A historical view retains its own policy. A pending change has to
        // preserve the current pins too. Publication repeats this under lock.
        if selected.sequence.is_none()
            && let Some(current) = db.select(&db.db, &instance, None).await?
        {
            selected.readiness.immutable_release =
                protect_releases(&current.bindings, &selected.bindings).is_ok();
        }
        Ok(selected.readiness)
    }

    pub(crate) async fn resolve_namespace(
        &self,
        wanted: Option<&str>,
        scope: &str,
        seconds: u64,
    ) -> Result<Option<(SnapshotContext, i64)>, SnapshotError> {
        let instance = self.namespace_instance()?;
        let db = ProjectionDb::open(self).await?;
        let Some(selected) = db.select(&db.db, &instance, wanted).await? else {
            if wanted.is_some() && db.select(&db.db, &instance, None).await?.is_some() {
                return Err(absent());
            }
            return Ok(None);
        };
        let sequence = selected.sequence.ok_or_else(absent)?;
        let root = db.directory(selected.root).await?.summary(selected.root);
        let scoped = Reader::new(db.clone(), root).scope(scope).await?;
        let config = self.config();
        let built = build_composite(
            &config.mst2,
            &selected.view,
            scope,
            scoped.page,
            selected.readiness,
        )?;
        db.bind(&built.snapshot_id, scoped).await?;
        let lease_id = format!("ns-{}", uuid::Uuid::new_v4());
        let statement = db.sql(
            "INSERT INTO @.mst2_namespace_lease(lease_id, snapshot_id, instance_id, view_id, scope, authorization_epoch, expires_at)
             VALUES($1, $2, $3, $4, $5, $6, floor(extract(epoch from clock_timestamp()))::bigint+$7)
             RETURNING expires_at",
            [
lease_id.clone().into(),
built.snapshot_id.clone().into(),
instance.into(),
view_id(&selected.view).into(),
scope.into(),
config.mst2.authorization_epoch.clone().into(),
(seconds.clamp(1,3600) as i64).into(),
],
        );
        let row = db
            .db
            .query_one_raw(statement)
            .await
            .map_err(db_error)?
            .ok_or_else(expired)?;
        let expires: i64 = row.try_get("", "expires_at").map_err(db_error)?;
        Ok(Some((
            SnapshotContext {
                built,
                commit_oid: selected.view.native().commit_oid().into(),
                root_tree_oid: selected.view.native().root_tree_oid().into(),
                lease_id,
                lease_expires_at_unix: expires as u64,
                authorization_epoch: 1,
            },
            sequence,
        )))
    }

    pub(super) async fn namespace_context(
        &self,
        sid: &str,
        lease: &str,
    ) -> Result<SnapshotContext, SnapshotError> {
        let db = ProjectionDb::open(self).await?;
        let instance = self.namespace_instance()?;
        let statement = db.sql(
            "SELECT l.scope, l.expires_at, v.manifest, v.view_id, v.directory_id, v.sequence
             FROM @.mst2_namespace_lease l JOIN @.mst2_namespace_view v USING(instance_id, view_id)
             WHERE l.instance_id=$1 AND l.snapshot_id=$2 AND l.lease_id=$3
             AND v.sequence IS NOT NULL AND l.expires_at>extract(epoch from clock_timestamp())
             AND l.authorization_epoch=$4",
            [
                instance.clone().into(),
                sid.into(),
                lease.into(),
                self.config().mst2.authorization_epoch.clone().into(),
            ],
        );
        let row = db
            .db
            .query_one_raw(statement)
            .await
            .map_err(db_error)?
            .ok_or_else(expired)?;
        let scope: String = row.try_get("", "scope").map_err(db_error)?;
        let expires: i64 = row.try_get("", "expires_at").map_err(db_error)?;
        let selected = db.attested(&db.db, &instance, row).await?;
        let view = selected.view;
        let root = db.root(sid).await?;
        let built = build_composite(
            &self.config().mst2,
            &view,
            &scope,
            root.page,
            selected.readiness,
        )?;
        if built.snapshot_id != sid {
            return Err(integrity("namespace lease descriptor mismatch"));
        }
        Ok(SnapshotContext {
            built,
            commit_oid: view.native().commit_oid().into(),
            root_tree_oid: view.native().root_tree_oid().into(),
            lease_id: lease.into(),
            lease_expires_at_unix: expires as u64,
            authorization_epoch: 1,
        })
    }

    pub(super) async fn namespace_authorization(
        &self,
        lease: &str,
    ) -> Result<Option<(String, String)>, SnapshotError> {
        let db = ProjectionDb::open(self).await?;
        let statement = db.sql(
            "SELECT snapshot_id, authorization_epoch FROM @.mst2_namespace_lease WHERE lease_id=$1
             AND instance_id=$2",
            [lease.into(), self.namespace_instance()?.into()],
        );
        db.db
            .query_one_raw(statement)
            .await
            .map_err(db_error)?
            .map(|row| {
                Ok((
                    row.try_get("", "snapshot_id").map_err(db_error)?,
                    row.try_get("", "authorization_epoch").map_err(db_error)?,
                ))
            })
            .transpose()
    }

    pub(super) async fn namespace_renew(
        &self,
        lease: &str,
        seconds: u64,
    ) -> Result<LeaseRenewed, SnapshotError> {
        let db = ProjectionDb::open(self).await?;
        let statement = db.sql(
            "UPDATE @.mst2_namespace_lease
             SET expires_at=greatest(expires_at, floor(extract(epoch from clock_timestamp()))::bigint+$3)
             WHERE lease_id=$1 AND instance_id=$2
             AND expires_at>extract(epoch from clock_timestamp()) AND authorization_epoch=$4
             RETURNING snapshot_id, expires_at",
            [
lease.into(),
self.namespace_instance()?.into(),
(seconds.clamp(1,3600) as i64).into(),
self.config().mst2.authorization_epoch.clone().into(),
],
        );
        let row = db
            .db
            .query_one_raw(statement)
            .await
            .map_err(db_error)?
            .ok_or_else(expired)?;
        Ok(LeaseRenewed {
            lease_id: lease.into(),
            snapshot_id: row.try_get("", "snapshot_id").map_err(db_error)?,
            expires_at_unix: row.try_get::<i64>("", "expires_at").map_err(db_error)? as u64,
        })
    }

    pub(super) async fn namespace_release(&self, lease: &str) -> Result<bool, SnapshotError> {
        let db = ProjectionDb::open(self).await?;
        Ok(db
            .db
            .execute_raw(db.sql(
                "DELETE FROM @.mst2_namespace_lease WHERE lease_id=$1 AND instance_id=$2",
                [lease.into(), self.namespace_instance()?.into()],
            ))
            .await
            .map_err(db_error)?
            .rows_affected()
            == 1)
    }
}

async fn db_txn_stage<C: ConnectionTrait>(
    db: &ProjectionDb,
    txn: &C,
    view: &NamespaceView,
    root: Id,
    inputs: &[(NamespaceBinding, Option<i64>)],
) -> Result<(), SnapshotError> {
    let instance = view.instance_id();
    let key = view_id(view);
    let statement = db.sql(
        "INSERT INTO @.mst2_namespace_view(instance_id, view_id, manifest, directory_id)
         VALUES($1, $2, $3, $4) ON CONFLICT DO NOTHING",
        [
            instance.into(),
            key.clone().into(),
            view.encode().into(),
            root.to_vec().into(),
        ],
    );
    txn.execute_raw(statement).await.map_err(db_error)?;
    for (binding, repo) in inputs {
        if let Some(repo) = repo {
            let source = binding.source().source_id();
            let statement = db.sql(
                "INSERT INTO @.mst2_namespace_source(instance_id, source_id, repo_id)
                 VALUES($1, $2, $3) ON CONFLICT DO NOTHING",
                [instance.into(), source.into(), (*repo).into()],
            );
            txn.execute_raw(statement).await.map_err(db_error)?;
            let statement = db.sql(
                "SELECT 1 FROM @.mst2_namespace_source WHERE instance_id=$1 AND source_id=$2
                 AND repo_id=$3",
                [instance.into(), source.into(), (*repo).into()],
            );
            if txn
                .query_one_raw(statement)
                .await
                .map_err(db_error)?
                .is_none()
            {
                return Err(integrity(
                    "source UUID cannot be reassigned to another repository",
                ));
            }
        }
        let statement = db.sql(
            "INSERT INTO @.mst2_namespace_binding(instance_id, view_id, binding_id, manifest)
             VALUES($1, $2, $3, $4) ON CONFLICT DO NOTHING",
            [
                instance.into(),
                key.clone().into(),
                binding.id().to_vec().into(),
                binding.encode().into(),
            ],
        );
        txn.execute_raw(statement).await.map_err(db_error)?;
    }
    Ok(())
}
