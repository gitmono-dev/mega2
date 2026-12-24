//! Publish a traces ref after its raw bytes are already durable.

use sea_orm::{ConnectionTrait, DatabaseBackend, DatabaseConnection, Statement, TransactionTrait};

#[cfg(test)]
use crate::jupiter::storage::trace_stream_storage::PublishRef;
use crate::{
    ceres::traces::{auth::PublishAuthority, checkpoint_history::CheckpointValidatedPublication},
    common::errors::MegaError,
    jupiter::{
        service::trace_target_service,
        storage::{
            mono_storage::MonoStorage,
            object_storage::MegaObjectStorageWrapper,
            trace_object_storage,
            trace_storage_state_storage::{PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode},
            trace_stream_storage::{self, PublishedRef, ScopeFacts},
            trace_target_storage::{self, TARGET_KIND_NATIVE},
            trace_typed_storage::{AdmissionObject, admit_publication},
        },
    },
};

/// Raw bytes that belong to one object in a publication.
#[cfg(test)]
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ObjectBytes {
    pub oid: String,
    pub bytes: Vec<u8>,
}

/// Bytes plus the ref update. The bytes are stored before the database transaction.
#[cfg(test)]
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PublishBytes {
    pub update: PublishRef,
    pub objects: Vec<ObjectBytes>,
}

/// One first-scope publication request.
#[cfg(test)]
pub struct FirstScopeRequest<'a> {
    pub path: &'a str,
    pub facts: &'a trace_stream_storage::ScopeFacts<'a>,
    pub request: &'a PublishBytes,
    pub authority: &'a crate::ceres::traces::auth::PublishAuthority<'a>,
}

enum ScopeUpdate<'a> {
    Prepared(&'a CheckpointValidatedPublication),
    #[cfg(test)]
    Legacy(&'a PublishRef),
}

pub(crate) struct PreparedScopeRequest<'a> {
    pub(crate) path: &'a str,
    pub(crate) facts: &'a ScopeFacts<'a>,
    pub(crate) prepared: &'a CheckpointValidatedPublication,
    pub(crate) authority: &'a PublishAuthority<'a>,
}

/// Which write seam a publication uses after reading storage state.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TypedWriteRoute {
    Legacy,
    TypedPrewrite,
    NotActive,
}

/// Read storage state once and pick the write seam.
///
/// `LegacyOnly` fails before any object write when storage is active.
/// `TypedV2` keeps the original object-key write in legacy and chooses the
/// typed prewrite only in active. Importing and ready call neither typed seam.
pub(crate) async fn typed_write_route<C>(
    db: &C,
    mode: TypedWriteMode,
) -> Result<TypedWriteRoute, MegaError>
where
    C: ConnectionTrait,
{
    let row = db
        .query_one_raw(Statement::from_string(
            DatabaseBackend::Postgres,
            "SELECT state AS v FROM trace_storage_state".to_owned(),
        ))
        .await?
        .ok_or_else(|| MegaError::Other("traces storage state row is missing".to_owned()))?;
    let state: String = row.try_get("", "v")?;
    if mode == TypedWriteMode::LegacyOnly {
        if state == "active" {
            return Err(MegaError::Traces(
                crate::common::errors::TracesError::StorageStateConflict,
            ));
        }
        return Ok(TypedWriteRoute::Legacy);
    }
    match state.as_str() {
        "legacy" => Ok(TypedWriteRoute::Legacy),
        "active" => Ok(TypedWriteRoute::TypedPrewrite),
        _ => Ok(TypedWriteRoute::NotActive),
    }
}

/// The prewrite state read outside the transaction must equal the state read
/// inside the publish transaction. A difference refuses the commit.
pub(crate) fn route_matches_transaction(
    route: TypedWriteRoute,
    in_transaction_state: &str,
) -> bool {
    match route {
        TypedWriteRoute::Legacy => in_transaction_state == "legacy",
        TypedWriteRoute::TypedPrewrite => in_transaction_state == "active",
        TypedWriteRoute::NotActive => {
            matches!(in_transaction_state, "importing" | "ready")
        }
    }
}

/// Set the typed-v2 mark at the transaction start. LegacyOnly never sets it.
pub(crate) async fn mark_typed_v2_at_transaction_start<C>(
    conn: &C,
    mode: TypedWriteMode,
) -> Result<(), MegaError>
where
    C: ConnectionTrait,
{
    if mode == TypedWriteMode::LegacyOnly {
        return Ok(());
    }
    crate::jupiter::storage::trace_typed_storage::mark_typed_v2_transaction(conn).await
}

/// Run exactly the seam this storage state selects. The test passes recording
/// stubs; production passes the real legacy and typed writes.
pub(crate) async fn route_prepared_write<L, T, FL, FT>(
    db: &DatabaseConnection,
    mode: TypedWriteMode,
    on_legacy: L,
    on_typed: T,
) -> Result<TypedWriteRoute, MegaError>
where
    L: FnOnce() -> FL,
    T: FnOnce() -> FT,
    FL: std::future::Future<Output = Result<(), MegaError>>,
    FT: std::future::Future<Output = Result<(), MegaError>>,
{
    let route = typed_write_route(db, mode).await?;
    match route {
        TypedWriteRoute::Legacy => on_legacy().await?,
        TypedWriteRoute::TypedPrewrite => on_typed().await?,
        TypedWriteRoute::NotActive => {}
    }
    Ok(route)
}

/// Stores raw bytes, then publishes membership, the tip, and the journal.
#[derive(Clone)]
pub struct TracePublishService {
    store: MegaObjectStorageWrapper,
    write_mode: TypedWriteMode,
}

impl TracePublishService {
    /// The existing constructor keeps legacy persistence.
    pub fn new(store: MegaObjectStorageWrapper) -> Self {
        Self {
            store,
            write_mode: TypedWriteMode::LegacyOnly,
        }
    }

    /// Explicit write mode for a caller that does not use the legacy default.
    pub fn with_typed_write_mode(store: MegaObjectStorageWrapper, mode: TypedWriteMode) -> Self {
        Self {
            store,
            write_mode: mode,
        }
    }

    pub fn write_mode(&self) -> TypedWriteMode {
        self.write_mode
    }

    /// The only production construction. TRB-10 flips the constant.
    pub fn production(store: MegaObjectStorageWrapper) -> Self {
        Self::with_typed_write_mode(store, PRODUCTION_TYPED_WRITE_MODE)
    }

    /// Durable blob bodies and the commit/tree witnesses for one publish.
    ///
    /// Blob bodies go to the final stream object key and are read back. Commit
    /// and tree raw bytes are returned for the publish transaction; they do
    /// not touch object storage. This function does not enter a transaction.
    pub(crate) async fn prewrite_prepared(
        &self,
        prepared: &CheckpointValidatedPublication,
    ) -> Result<Vec<(String, String, String, Vec<u8>)>, MegaError> {
        let update = prepared.update();
        let mut typed = Vec::new();
        for oid in &update.object_oids {
            let Some(bytes) = prepared.incoming_bytes(oid).await? else {
                continue;
            };
            let verified = super::trace_object_service::verify_raw_object(
                &update.hash_kind,
                oid,
                bytes.clone(),
                prepared.control(),
            )
            .await?;
            let object_type = verified.object_type().as_str().to_owned();
            if object_type == "blob" {
                trace_object_storage::put_raw(
                    &self.store,
                    &update.stream_id,
                    &update.hash_kind,
                    oid,
                    &bytes,
                )
                .await?;
                let stored = trace_object_storage::get_raw(
                    &self.store,
                    &update.stream_id,
                    &update.hash_kind,
                    oid,
                )
                .await?
                .ok_or(MegaError::Traces(
                    crate::common::errors::TracesError::ObjectIntegrity,
                ))?;
                if stored != bytes {
                    return Err(MegaError::Traces(
                        crate::common::errors::TracesError::ObjectIntegrity,
                    ));
                }
            } else {
                typed.push((oid.clone(), update.hash_kind.clone(), object_type, bytes));
            }
        }
        Ok(typed)
    }

    /// Admit this publish before any object write. Only TypedV2 on active
    /// storage enters the gate; every other combination keeps the old path.
    async fn admit_prepared(
        &self,
        db: &DatabaseConnection,
        prepared: &CheckpointValidatedPublication,
    ) -> Result<Option<(String, Vec<(String, String, String, Vec<u8>)>)>, MegaError> {
        if self.write_mode != TypedWriteMode::TypedV2 {
            return Ok(None);
        }
        if typed_write_route(db, self.write_mode).await? != TypedWriteRoute::TypedPrewrite {
            return Ok(None);
        }
        let update = prepared.update();
        let mut objects = Vec::new();
        for oid in &update.object_oids {
            let Some(bytes) = prepared.incoming_bytes(oid).await? else {
                continue;
            };
            let verified = super::trace_object_service::verify_raw_object(
                &update.hash_kind,
                oid,
                bytes.clone(),
                prepared.control(),
            )
            .await?;
            objects.push(AdmissionObject {
                oid: oid.clone(),
                hash_kind: update.hash_kind.clone(),
                object_type: verified.object_type().as_str().to_owned(),
                typed_bytes: i64::try_from(bytes.len()).unwrap_or(i64::MAX),
            });
        }
        let admission =
            admit_publication(db, &update.stream_id, &update.idempotency_key, &objects).await?;
        let mut typed = Vec::new();
        for oid in &update.object_oids {
            let Some(bytes) = prepared.incoming_bytes(oid).await? else {
                continue;
            };
            let verified = super::trace_object_service::verify_raw_object(
                &update.hash_kind,
                oid,
                bytes.clone(),
                prepared.control(),
            )
            .await?;
            let object_type = verified.object_type().as_str().to_owned();
            typed.push((oid.clone(), update.hash_kind.clone(), object_type, bytes));
        }
        Ok(Some((admission.publish_id, typed)))
    }

    pub fn mock() -> Self {
        Self::new(crate::jupiter::storage::object_storage::mock_object_storage())
    }

    async fn store_prepared(
        &self,
        prepared: &CheckpointValidatedPublication,
        skip: Option<&std::collections::HashSet<String>>,
    ) -> Result<(), MegaError> {
        trace_stream_storage::preflight(prepared.update())?;
        for oid in &prepared.update().object_oids {
            if skip.is_some_and(|skip| skip.contains(oid)) {
                continue;
            }
            if let Some(bytes) = prepared.incoming_bytes(oid).await? {
                prepared
                    .control()
                    .run(trace_object_storage::put_raw(
                        &self.store,
                        &prepared.update().stream_id,
                        &prepared.update().hash_kind,
                        oid,
                        &bytes,
                    ))
                    .await
                    .map_err(super::trace_object_service::raw_storage_error)?;
            }
        }
        prepared.control().check()
    }

    // Publication requires the sealed history-policy witness.
    pub(crate) async fn publish_prepared(
        &self,
        db: &DatabaseConnection,
        prepared: &CheckpointValidatedPublication,
        authority: &PublishAuthority<'_>,
    ) -> Result<PublishedRef, MegaError> {
        let typed = self.admit_prepared(db, prepared).await.map_err(|error| {
            tracing::error!(error = ?error, "typed publish admission failed");
            error
        })?;
        let skip: Option<std::collections::HashSet<String>> = typed.as_ref().map(|(_, objects)| {
            objects
                .iter()
                .filter(|object| object.2 != "blob")
                .map(|object| object.0.clone())
                .collect()
        });
        self.store_prepared(prepared, skip.as_ref()).await?;
        let typed_ref =
            typed.as_ref().map(
                |(publish_id, objects)| trace_stream_storage::TypedTxnObjects {
                    publish_id,
                    objects,
                },
            );
        let result =
            trace_stream_storage::publish_prepared_ref(db, prepared, authority, typed_ref.as_ref())
                .await;
        match result {
            Ok(published) => Ok(published),
            Err(_error)
                if self.write_mode == TypedWriteMode::TypedV2
                    && trace_stream_storage::journal_visible_after_unknown(
                        db,
                        &prepared.update().stream_id,
                        &prepared.update().idempotency_key,
                        &prepared.update().new_tip,
                    )
                    .await
                    .unwrap_or(false) =>
            {
                trace_stream_storage::publish_prepared_ref(
                    db,
                    prepared,
                    authority,
                    typed_ref.as_ref(),
                )
                .await
                .map_err(super::trace_object_service::raw_storage_error)
            }
            Err(error) => {
                tracing::error!(error = ?error, "typed publish transaction failed");
                Err(super::trace_object_service::raw_storage_error(error))
            }
        }
    }

    pub(crate) async fn publish_prepared_first_scope(
        &self,
        config: &crate::config::MonoConfig,
        db: &DatabaseConnection,
        mono: &MonoStorage,
        scope: &PreparedScopeRequest<'_>,
    ) -> Result<PublishedRef, MegaError> {
        self.publish_prepared_first_scope_inner(config, db, mono, scope)
            .await
            .map_err(super::trace_object_service::raw_storage_error)
    }

    async fn publish_prepared_first_scope_inner(
        &self,
        config: &crate::config::MonoConfig,
        db: &DatabaseConnection,
        mono: &MonoStorage,
        scope: &PreparedScopeRequest<'_>,
    ) -> Result<PublishedRef, MegaError> {
        let prepared = scope.prepared;
        if prepared.update().stream_id != scope.facts.stream_id
            || prepared.update().hash_kind != scope.facts.hash_kind
        {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        let typed = self.admit_prepared(db, prepared).await?;
        let skip: Option<std::collections::HashSet<String>> = typed.as_ref().map(|(_, objects)| {
            objects
                .iter()
                .filter(|object| object.2 != "blob")
                .map(|object| object.0.clone())
                .collect()
        });
        self.store_prepared(prepared, skip.as_ref()).await?;
        let path = trace_target_storage::strict_canonical_project_path(scope.path)
            .map_err(|_| crate::ceres::traces::auth::publish_rejection())?;
        let control = prepared.control();
        let txn = control.run(async { Ok(db.begin().await?) }).await?;
        let typed_ref =
            typed.as_ref().map(
                |(publish_id, objects)| trace_stream_storage::TypedTxnObjects {
                    publish_id,
                    objects,
                },
            );
        let result = control
            .run(Self::publish_first_scope_in_txn(
                &txn,
                config,
                mono,
                &path,
                scope.facts,
                ScopeUpdate::Prepared(prepared),
                scope.authority,
                typed_ref.as_ref(),
            ))
            .await;
        match result {
            Ok(published) => {
                control.check()?;
                txn.commit().await?;
                Ok(published)
            }
            Err(error) => {
                txn.rollback().await?;
                Err(error)
            }
        }
    }

    #[cfg(test)]
    pub async fn publish(
        &self,
        db: &sea_orm::DatabaseConnection,
        request: &PublishBytes,
        authority: &crate::ceres::traces::auth::PublishAuthority<'_>,
    ) -> Result<PublishedRef, MegaError> {
        trace_stream_storage::preflight(&request.update)?;
        for oid in &request.update.object_oids {
            let bytes = request
                .objects
                .iter()
                .find(|object| object.oid.eq_ignore_ascii_case(oid))
                .ok_or_else(|| {
                    MegaError::Traces(crate::common::errors::TracesError::InvalidParameter)
                })?;
            trace_object_storage::put_raw(
                &self.store,
                &request.update.stream_id,
                &request.update.hash_kind,
                oid,
                &bytes.bytes,
            )
            .await?;
        }
        trace_stream_storage::publish_ref(db, &request.update, authority).await
    }

    /// Publish a scope's first ref. The native target binding, the stream
    /// identity and the ref publication share one database transaction; raw
    /// bytes are durable before it. A rejection leaves no target or stream row.
    #[cfg(test)]
    pub async fn publish_first_scope(
        &self,
        config: &crate::config::MonoConfig,
        db: &DatabaseConnection,
        mono: &MonoStorage,
        scope: &FirstScopeRequest<'_>,
    ) -> Result<PublishedRef, MegaError> {
        let FirstScopeRequest {
            path,
            facts,
            request,
            authority,
        } = *scope;
        trace_stream_storage::preflight(&request.update)?;
        if request.update.stream_id != facts.stream_id
            || request.update.hash_kind != facts.hash_kind
        {
            return Err(MegaError::Other(
                "first scope facts and ref update disagree".into(),
            ));
        }
        for oid in &request.update.object_oids {
            let bytes = request
                .objects
                .iter()
                .find(|object| object.oid.eq_ignore_ascii_case(oid))
                .ok_or_else(|| {
                    MegaError::Traces(crate::common::errors::TracesError::InvalidParameter)
                })?;
            trace_object_storage::put_raw(
                &self.store,
                &request.update.stream_id,
                &request.update.hash_kind,
                oid,
                &bytes.bytes,
            )
            .await?;
        }
        let path = trace_target_storage::strict_canonical_project_path(path)
            .map_err(|_| crate::ceres::traces::auth::publish_rejection())?;
        let txn = db.begin().await?;
        let published = Self::publish_first_scope_in_txn(
            &txn,
            config,
            mono,
            &path,
            facts,
            ScopeUpdate::Legacy(&request.update),
            authority,
            None,
        )
        .await;
        match published {
            Ok(published) => {
                txn.commit().await?;
                Ok(published)
            }
            Err(err) => {
                txn.rollback().await?;
                Err(err)
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    async fn publish_first_scope_in_txn(
        txn: &sea_orm::DatabaseTransaction,
        config: &crate::config::MonoConfig,
        mono: &MonoStorage,
        path: &str,
        facts: &ScopeFacts<'_>,
        update: ScopeUpdate<'_>,
        authority: &PublishAuthority<'_>,
        typed: Option<&trace_stream_storage::TypedTxnObjects<'_>>,
    ) -> Result<PublishedRef, MegaError> {
        let Some(root) = mono.lock_native_root_in_txn(txn).await? else {
            return Err(MegaError::Other("native root is missing".into()));
        };
        // The trace stream hash is negotiated independently. The native root
        // must be decoded with the server's configured repository algorithm,
        // even when this task resumes on a thread with a different default.
        let eligible = mono
            .resolve_path_tree_hash_in_txn_with_kind(
                &root.ref_tree_hash,
                path,
                txn,
                config.object_hash_kind()?,
            )
            .await?;
        if eligible.is_none() {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        // The caller's authorization decision is binding: its path and expected
        // generation stay untouched, so a rebind or generation change between
        // authorization and this transaction is rejected by the recheck instead
        // of being compared against itself.
        let authorized =
            trace_target_storage::strict_canonical_project_path(authority.authorized_path)
                .map_err(|_| crate::ceres::traces::auth::publish_rejection())?;
        if authorized != path {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        // A path inside the ImportRepo namespace never gets a native binding,
        // even when no target row exists there yet.
        if crate::ceres::pack::path_policy::in_import_namespace(config, path) {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        let target = trace_target_service::bind_first_native_write(txn, path).await?;
        if target.target_kind != TARGET_KIND_NATIVE {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        // A path-level authorization carries no target id; an authorization
        // that named a target must still name the same binding. Otherwise a
        // retired target's grant would silently apply to its replacement.
        if !authority.target_id.is_empty() && authority.target_id != target.id {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        if !facts.target_id.is_empty() && facts.target_id != target.id {
            return Err(crate::ceres::traces::auth::publish_rejection());
        }
        let scoped_authority = PublishAuthority {
            target_id: &target.id,
            ..*authority
        };
        let scoped_facts = ScopeFacts {
            target_id: &target.id,
            ..*facts
        };
        match update {
            ScopeUpdate::Prepared(prepared) => {
                trace_stream_storage::publish_prepared_scope_in_txn(
                    txn,
                    &scoped_facts,
                    prepared,
                    &scoped_authority,
                    typed,
                )
                .await
            }
            #[cfg(test)]
            ScopeUpdate::Legacy(update) => {
                trace_stream_storage::publish_scope_in_txn(
                    txn,
                    &scoped_facts,
                    update,
                    &scoped_authority,
                )
                .await
            }
        }
    }

    /// Stage objects in quarantine, then publish only a closed set.
    #[cfg(test)]
    pub async fn publish_quarantine(
        &self,
        db: &sea_orm::DatabaseConnection,
        ingest_id: &str,
        budget: crate::ceres::traces::ingest::UnpackBudget,
        objects: &[crate::ceres::traces::ingest::LooseObject],
        update: &PublishRef,
        authority: &crate::ceres::traces::auth::PublishAuthority<'_>,
    ) -> Result<PublishedRef, MegaError> {
        trace_stream_storage::preflight(update)?;
        crate::ceres::traces::ingest::unpack_into_quarantine(
            &self.store,
            ingest_id,
            &update.hash_kind,
            budget,
            objects,
        )
        .await?;
        crate::ceres::traces::ingest::require_closure(
            db,
            &self.store,
            &update.stream_id,
            &update.hash_kind,
            objects,
        )
        .await?;
        for object in objects {
            trace_object_storage::put_raw(
                &self.store,
                &update.stream_id,
                &update.hash_kind,
                &object.declared_oid,
                &object.payload,
            )
            .await?;
        }
        let mut required = update.object_oids.clone();
        required.push(update.new_tip.clone());
        for commit in &update.commits {
            required.push(commit.oid.clone());
        }
        crate::ceres::traces::ingest::require_durable_oids(
            db,
            &self.store,
            &update.stream_id,
            &update.hash_kind,
            &required,
        )
        .await?;
        trace_stream_storage::publish_ref(db, update, authority).await
    }
}

#[cfg(test)]
mod tests {
    use sea_orm::{ActiveModelTrait, ColumnTrait, EntityTrait, PaginatorTrait, QueryFilter, Set};
    use uuid::Uuid;

    use super::*;
    use crate::{
        callisto::{trace_object, trace_principal, trace_stream, trace_target},
        jupiter::{
            migration::apply_migrations,
            storage::{
                trace_object_storage,
                trace_stream_storage::{CommitParentList, ExpectedOldTip, TRACES_REF},
            },
            tests::test_db_connection,
        },
    };

    #[tokio::test]
    async fn trace_typed_unconfirmed_bytes() {
        use crate::jupiter::storage::trace_typed_storage::{
            AdmissionObject, PublishOutcome, SAMPLE_BUDGET_UNIT_BYTES, VolumeSample,
            acknowledge_wal_reflected, admit_publication, evaluate_volume_budget, finish_publish,
        };

        // The budget comparison adds the unconfirmed bytes to the base budget.
        let base = SAMPLE_BUDGET_UNIT_BYTES * 4;
        let sample = |free| VolumeSample {
            free_bytes: free,
            used_bytes: 0,
            volume_id: "same".to_owned(),
            sampled_at: chrono::Utc::now().fixed_offset(),
        };
        assert!(
            evaluate_volume_budget(
                &sample(base * 2 + 10),
                &sample(base * 2 + 10),
                Some(1),
                Some(1),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                11,
                0,
            )
            .is_err()
        );
        assert!(
            evaluate_volume_budget(
                &sample(base * 2 + 10),
                &sample(base * 2 + 10),
                Some(1),
                Some(1),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                10,
                0,
            )
            .is_ok()
        );

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes,
                data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes,
                data_unconfirmed_bytes, wal_unconfirmed_bytes
             ) VALUES (true, 100000, 'closed', 0, 'same', 'same', 3600,
                1, 2, 0, 3, 0, 0, 0, 5, 7, 11, 13, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('same', 100000000000, 100, clock_timestamp() + interval '5 seconds', 'same')",
        )
        .await
        .expect("reading");
        let objects = vec![AdmissionObject {
            oid: "3".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "commit".to_owned(),
            typed_bytes: 100,
        }];
        let read_pair = |db: &sea_orm::DatabaseConnection| {
            let db = db.clone();
            async move {
                let row = db
                    .query_one_raw(Statement::from_string(
                        DatabaseBackend::Postgres,
                        "SELECT data_unconfirmed_bytes, wal_unconfirmed_bytes, data_seen_relation_bytes, wal_seen_directory_bytes, wal_unconfirmed_bytes AS w FROM trace_typed_admission".to_owned(),
                    ))
                    .await
                    .expect("unconfirmed")
                    .expect("unconfirmed row");
                (
                    row.try_get::<Option<i64>>("", "data_unconfirmed_bytes")
                        .unwrap()
                        .unwrap_or(0),
                    row.try_get::<Option<i64>>("", "wal_unconfirmed_bytes")
                        .unwrap()
                        .unwrap_or(0),
                    row.try_get::<Option<i64>>("", "data_seen_relation_bytes")
                        .unwrap(),
                    row.try_get::<Option<i64>>("", "wal_seen_directory_bytes")
                        .unwrap(),
                )
            }
        };

        // Commit: data += raw * data coefficient + objects * per-object + fixed;
        // WAL += raw * WAL coefficient + objects * per-object + fixed.
        let commit = admit_publication(&db, "stream-72", "idem-72-commit", &objects)
            .await
            .expect("commit admit");
        finish_publish(&db, &commit.publish_id, None, PublishOutcome::Commit)
            .await
            .expect("commit finish");
        let (data, wal, seen, wal_seen) = read_pair(&db).await;
        assert_eq!(data, 100 * 3 + 7 + 5);
        assert_eq!(wal, 100 * 2 + 13 + 11);
        assert!(seen.is_some());
        assert!(wal_seen.is_some());
        // A second finish of the same row does not add again.
        finish_publish(&db, &commit.publish_id, None, PublishOutcome::Commit)
            .await
            .expect("second finish");
        assert_eq!(read_pair(&db).await.0, data);
        assert_eq!(read_pair(&db).await.1, wal);

        // Rollback adds WAL only.
        let rollback = admit_publication(&db, "stream-72", "idem-72-rollback", &objects)
            .await
            .expect("rollback admit");
        finish_publish(&db, &rollback.publish_id, None, PublishOutcome::Rollback)
            .await
            .expect("rollback finish");
        let (data2, wal2, _, _) = read_pair(&db).await;
        assert_eq!(data2, data);
        assert_eq!(wal2, wal + 100 * 2 + 13 + 11);

        // Cancel adds neither.
        let cancel = admit_publication(&db, "stream-72", "idem-72-cancel", &objects)
            .await
            .expect("cancel admit");
        finish_publish(&db, &cancel.publish_id, None, PublishOutcome::Cancel)
            .await
            .expect("cancel finish");
        let (data3, wal3, _, _) = read_pair(&db).await;
        assert_eq!(data3, data2);
        assert_eq!(wal3, wal2);

        // The operator acknowledgement clears WAL and records the seen bytes,
        // and it does not touch the data side.
        acknowledge_wal_reflected(&db, 777)
            .await
            .expect("acknowledge");
        let (data4, wal4, _, wal_seen4) = read_pair(&db).await;
        assert_eq!(wal4, 0);
        assert_eq!(data4, data3);
        assert_eq!(wal_seen4, Some(777));

        // A NULL fixed cost refuses the next admission.
        for column in [
            "data_fixed_bytes",
            "data_per_object_bytes",
            "wal_fixed_bytes",
            "wal_per_object_bytes",
        ] {
            db.execute_unprepared(&format!(
                "UPDATE trace_typed_admission SET {column} = NULL WHERE singleton"
            ))
            .await
            .expect("null fixed");
            assert!(
                admit_publication(&db, "stream-72", &format!("idem-null-{column}"), &objects)
                    .await
                    .is_err(),
                "{column}"
            );
            db.execute_unprepared(&format!(
                "UPDATE trace_typed_admission SET {column} = 0 WHERE singleton"
            ))
            .await
            .expect("restore fixed");
        }

        // Zero raw bytes still add the per-object and fixed costs.
        let zero_objects = vec![AdmissionObject {
            oid: "4".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "blob".to_owned(),
            typed_bytes: 0,
        }];
        let zero = admit_publication(&db, "stream-72", "idem-72-zero", &zero_objects)
            .await
            .expect("zero admit");
        finish_publish(&db, &zero.publish_id, None, PublishOutcome::Commit)
            .await
            .expect("zero finish");
        let (data5, _wal5, _, _) = read_pair(&db).await;
        assert!(data5 >= data4);
    }

    #[tokio::test]
    async fn trace_typed_sample_count() {
        use crate::jupiter::storage::trace_typed_storage::{
            AdmissionObject, admit_publication, finish_publish,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 100000, 'closed', 0, 'same', 'same', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        let set_sample = |offset_seconds: i64,
                          free: i64,
                          data_id: &'static str,
                          _wal_id: &'static str| {
            let db = db.clone();
            async move {
                db.execute_unprepared(&format!(
                    "DELETE FROM mega2_volume_reading;
                     INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
                     VALUES ('same', {free}, 1, clock_timestamp() + interval '{offset_seconds} seconds', '{data_id}')"
                ))
                .await
                .expect("sample row");
            }
        };
        set_sample(1, 10_000_000_000, "same", "same").await;
        let objects = vec![AdmissionObject {
            oid: "9".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "commit".to_owned(),
            typed_bytes: 1,
        }];
        let mut admitted = Vec::new();
        for index in 0..4 {
            admitted.push(
                admit_publication(&db, "stream-70", &format!("idem-70-{index}"), &objects)
                    .await
                    .expect("admit inside limit"),
            );
        }
        // The fifth publish on the same sampled_at is refused even though four
        // earlier publishes ended.
        assert!(
            admit_publication(&db, "stream-70", "idem-70-4", &objects)
                .await
                .is_err()
        );
        for admission in &admitted {
            finish_publish(
                &db,
                &admission.publish_id,
                None,
                crate::jupiter::storage::trace_typed_storage::PublishOutcome::Commit,
            )
            .await
            .expect("finish");
        }
        assert!(
            admit_publication(&db, "stream-70", "idem-70-5", &objects)
                .await
                .is_err(),
            "ended publishes still count on the same sample"
        );

        // A later sample after every counted publish ended resets the count
        // even when free space did not fall.
        set_sample(2, 12_000_000_000, "same", "same").await;
        let after_reset = admit_publication(&db, "stream-70", "idem-70-6", &objects)
            .await
            .expect("later sample resets");
        let count: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT sample_admitted_count AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(count, 1);
        finish_publish(
            &db,
            &after_reset.publish_id,
            None,
            crate::jupiter::storage::trace_typed_storage::PublishOutcome::Commit,
        )
        .await
        .expect("finish reset wave");

        // A later sample does not clear the count while a counted publish is
        // unfinished, and a missing completion row does not clear it either.
        set_sample(3, 12_000_000_000, "same", "same").await;
        let mut wave = Vec::new();
        for index in 0..4 {
            wave.push(
                admit_publication(&db, "stream-70", &format!("idem-70-wave-{index}"), &objects)
                    .await
                    .expect("wave admit"),
            );
        }
        set_sample(4, 12_000_000_000, "same", "same").await;
        assert!(
            admit_publication(&db, "stream-70", "idem-70-blocked", &objects)
                .await
                .is_err()
        );
        db.execute_unprepared("DELETE FROM mega2_admission_publish")
            .await
            .expect("delete completion rows");
        set_sample(5, 12_000_000_000, "same", "same").await;
        assert!(
            admit_publication(&db, "stream-70", "idem-70-missing", &objects)
                .await
                .is_err(),
            "missing completion rows do not clear the count"
        );
        // The singleton carries no old free-byte column.
        let old_free: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = 'trace_typed_admission'
                   AND column_name IN ('old_free_bytes', 'last_free_bytes')"
                    .to_owned(),
            ))
            .await
            .expect("old free")
            .expect("old free row")
            .try_get("", "v")
            .expect("old free");
        assert_eq!(old_free, 0);

        // Different volume ids still enforce the same count.
        let _ = &wave;
        let db2_temp = tempfile::TempDir::new().expect("temp dir 2");
        let db2 = test_db_connection(db2_temp.path()).await;
        apply_migrations(&db2, false).await.expect("migrations 2");
        db2.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active 2");
        db2.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 100000, 'closed', 0, 'vol-a', 'vol-b', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission 2");
        db2.execute_unprepared(
            "DELETE FROM mega2_volume_reading;
             INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('vol-a', 10000000000, 1, clock_timestamp() + interval '1 second', 'vol-a'),
                    ('vol-b', 10000000000, 1, clock_timestamp() + interval '1 second', 'vol-b')",
        )
        .await
        .expect("different volumes");
        for index in 0..4 {
            admit_publication(&db2, "stream-70b", &format!("idem-70b-{index}"), &objects)
                .await
                .expect("different-volume admit");
        }
        assert!(
            admit_publication(&db2, "stream-70b", "idem-70b-4", &objects)
                .await
                .is_err(),
            "different volume ids still count"
        );
    }

    #[tokio::test]
    async fn trace_typed_publish_done() {
        use sea_orm::sqlx;

        use crate::jupiter::storage::trace_typed_storage::{
            AdmissionObject, admit_publication, finish_publish, mark_publish_started,
            publish_lock_held, reconcile_expired_reservations, recover_finished_publishes,
            set_publish_journal_id,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 1000, 'closed', 0, 'trb71-data', 'trb71-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('trb71-data', 10000000000, 1, clock_timestamp(), 'trb71-data'),
                    ('trb71-wal', 10000000000, 1, clock_timestamp(), 'trb71-wal')",
        )
        .await
        .expect("readings");
        let objects = vec![
            AdmissionObject {
                oid: "1".repeat(40),
                hash_kind: "sha1".to_owned(),
                object_type: "commit".to_owned(),
                typed_bytes: 11,
            },
            AdmissionObject {
                oid: "2".repeat(40),
                hash_kind: "sha1".to_owned(),
                object_type: "blob".to_owned(),
                typed_bytes: 99,
            },
        ];
        let admitted = admit_publication(&db, "stream-71", "idem-71", &objects)
            .await
            .expect("admit");

        // The same admission transaction wrote one unfinished completion row
        // with its publish identity and byte/object witnesses.
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT status, started, stream_id, idempotency_key, commit_tree_raw_bytes, \
                        object_count, journal_id, finished_at \
                 FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("completion query")
            .expect("completion row");
        assert_eq!(row.try_get::<String>("", "status").unwrap(), "pending");
        assert!(!row.try_get::<bool>("", "started").unwrap());
        assert_eq!(row.try_get::<String>("", "stream_id").unwrap(), "stream-71");
        assert_eq!(
            row.try_get::<String>("", "idempotency_key").unwrap(),
            "idem-71"
        );
        assert_eq!(row.try_get::<i64>("", "commit_tree_raw_bytes").unwrap(), 11);
        assert_eq!(row.try_get::<i64>("", "object_count").unwrap(), 2);
        assert!(
            row.try_get::<Option<String>>("", "journal_id")
                .unwrap()
                .is_none()
        );
        assert!(
            row.try_get::<Option<chrono::DateTime<chrono::FixedOffset>>>("", "finished_at")
                .unwrap()
                .is_none()
        );
        let reservations: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation".to_owned(),
            ))
            .await
            .expect("reservation count")
            .expect("reservation row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(reservations, 2);
        assert_ne!(admitted.publish_id, admitted.reservation_ids[0]);

        // A 300-second reconcile may delete the expired reservation row while
        // the publish is still running; the completion row stays unfinished.
        db.execute_unprepared(
            "UPDATE trace_typed_reservation SET expires_at = clock_timestamp() - interval '1 second'",
        )
        .await
        .expect("expire reservations");
        reconcile_expired_reservations(&db)
            .await
            .expect("reconcile");
        let status: String = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT status AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("status")
            .expect("status row")
            .try_get("", "v")
            .expect("status");
        assert_eq!(status, "pending");

        // A still-held advisory lock keeps recovery unfinished.
        let pool = db.get_postgres_connection_pool().clone();
        let mut guard = pool.acquire().await.expect("guard connection");
        sqlx::raw_sql(sqlx::AssertSqlSafe(format!(
            "SELECT pg_advisory_lock(hashtext('{}'), hashtext('mega2-admission'))",
            admitted.publish_id
        )))
        .execute(&mut *guard)
        .await
        .expect("advisory lock");
        assert!(
            publish_lock_held(&db, &admitted.publish_id)
                .await
                .expect("lock held")
        );
        assert_eq!(recover_finished_publishes(&db).await.expect("recover"), 0);
        let backend_pid: i32 = sqlx::query_scalar("SELECT pg_backend_pid()")
            .fetch_one(&mut *guard)
            .await
            .expect("backend pid");
        assert!(backend_pid > 0);
        sqlx::raw_sql(sqlx::AssertSqlSafe(format!(
            "SELECT pg_advisory_unlock(hashtext('{}'), hashtext('mega2-admission'))",
            admitted.publish_id
        )))
        .execute(&mut *guard)
        .await
        .expect("advisory unlock");
        drop(guard);

        // A journal id written inside the publish transaction rolls back with it.
        let txn = db.begin().await.expect("publish txn");
        mark_publish_started(&db, &admitted.publish_id)
            .await
            .expect("started before publish");
        set_publish_journal_id(&txn, &admitted.publish_id, "journal-71")
            .await
            .expect("journal id");
        txn.rollback().await.expect("publish rollback");
        let started: bool = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT started AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("started")
            .expect("started row")
            .try_get("", "v")
            .expect("started");
        assert!(started, "rollback keeps started");
        let journal: Option<String> = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT journal_id AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("journal")
            .expect("journal row")
            .try_get("", "v")
            .expect("journal");
        assert!(journal.is_none(), "journal id rolled back");

        // Vanished lock, no journal, started true: recovery records a rollback.
        let finished = recover_finished_publishes(&db)
            .await
            .expect("recover rollback");
        assert_eq!(finished, 1);
        let first_finished: chrono::DateTime<chrono::FixedOffset> = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT finished_at AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("finished at")
            .expect("finished row")
            .try_get("", "v")
            .expect("finished at");
        assert_eq!(recover_finished_publishes(&db).await.expect("again"), 0);
        let second_finished: chrono::DateTime<chrono::FixedOffset> = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT finished_at AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(admitted.publish_id.clone())],
            ))
            .await
            .expect("finished at")
            .expect("finished row")
            .try_get("", "v")
            .expect("finished at");
        assert_eq!(first_finished, second_finished);

        // A journal id that names an existing trace_ref_update row is a commit.
        let second = admit_publication(&db, "stream-71b", "idem-71b", &objects)
            .await
            .expect("second admit");
        let stream = uuid::Uuid::new_v4().to_string();
        let journal_id = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!(
            "INSERT INTO trace_principal (id) VALUES ('{}')",
            uuid::Uuid::new_v4()
        ))
        .await
        .expect("principal");
        let principal: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT id AS v FROM trace_principal LIMIT 1".to_owned(),
            ))
            .await
            .expect("principal")
            .expect("principal row")
            .try_get("", "v")
            .expect("principal");
        let target = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!(
            "INSERT INTO trace_target (id, target_kind, project_path, active) VALUES ('{target}', 'native', '/t/{target}', true)"
        ))
        .await
        .expect("target");
        let fence_txn = db.begin().await.expect("fence txn");
        fence_txn
            .execute_unprepared(
                "SELECT pg_catalog.set_config('mega2.typed_write', 'typed-v2', true)",
            )
            .await
            .expect("typed mark");
        fence_txn
            .execute_unprepared(&format!(
                "INSERT INTO trace_stream (id, principal_id, target_id, source_repo_id, epoch_id, hash_kind, tip_oid)
                 VALUES ('{stream}', '{principal}', '{target}', 's', '{}', 'sha1', NULL)",
                uuid::Uuid::new_v4()
            ))
            .await
            .expect("stream");
        fence_txn
            .execute_unprepared(&format!(
                "INSERT INTO trace_ref_update (id, stream_id, ref_sequence, idempotency_key, new_tip, state, attempt_count)
                 VALUES ('{journal_id}', '{stream}', 1, '{}', '{}', 'pending', 0)",
                uuid::Uuid::new_v4(),
                "a".repeat(40)
            ))
            .await
            .expect("journal row");
        fence_txn.commit().await.expect("fence commit");
        let txn = db.begin().await.expect("commit txn");
        set_publish_journal_id(&txn, &second.publish_id, &journal_id)
            .await
            .expect("journal id commit");
        txn.commit().await.expect("commit");
        assert_eq!(
            recover_finished_publishes(&db)
                .await
                .expect("commit recover"),
            1
        );
        let status: String = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT status AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(second.publish_id.clone())],
            ))
            .await
            .expect("status")
            .expect("status row")
            .try_get("", "v")
            .expect("status");
        assert_eq!(status, "finished");

        // A journal id that does not name a row is not a commit.
        let third = admit_publication(&db, "stream-71c", "idem-71c", &objects)
            .await
            .expect("third admit");
        let txn = db.begin().await.expect("missing journal txn");
        set_publish_journal_id(&txn, &third.publish_id, &uuid::Uuid::new_v4().to_string())
            .await
            .expect("missing journal id");
        txn.commit().await.expect("commit missing journal");
        assert_eq!(
            recover_finished_publishes(&db)
                .await
                .expect("missing recover"),
            0
        );

        // Known commit, known rollback, and cancel each finish the row at once.
        finish_publish(
            &db,
            &third.publish_id,
            None,
            crate::jupiter::storage::trace_typed_storage::PublishOutcome::Cancel,
        )
        .await
        .expect("cancel finish");
        let status: String = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT status AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(third.publish_id.clone())],
            ))
            .await
            .expect("status")
            .expect("status row")
            .try_get("", "v")
            .expect("status");
        assert_eq!(status, "finished");

        // A vanished lock with started false is a cancel during recovery.
        let fourth = admit_publication(&db, "stream-71d", "idem-71d", &objects)
            .await
            .expect("fourth admit");
        assert_eq!(
            recover_finished_publishes(&db)
                .await
                .expect("cancel recover"),
            1
        );
        let status: String = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT status AS v FROM mega2_admission_publish WHERE reservation_id = $1",
                [sea_orm::Value::from(fourth.publish_id.clone())],
            ))
            .await
            .expect("status")
            .expect("status row")
            .try_get("", "v")
            .expect("status");
        assert_eq!(status, "finished");
    }

    #[tokio::test]
    async fn trace_typed_publish_disk() {
        use crate::jupiter::storage::trace_typed_storage::{
            AdmissionObject, SAMPLE_BUDGET_UNIT_BYTES, VolumeSample, admit_publication,
            evaluate_volume_budget,
        };

        let budget = SAMPLE_BUDGET_UNIT_BYTES * 4;
        let data = |free: i64, id: &str| VolumeSample {
            free_bytes: free,
            used_bytes: 0,
            volume_id: id.to_owned(),
            sampled_at: chrono::Utc::now().fixed_offset(),
        };
        // One instance, coefficient 1, no external bytes or margin.
        let check = |d: &VolumeSample, w: &VolumeSample| {
            evaluate_volume_budget(
                d,
                w,
                Some(1),
                Some(1),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            )
        };

        // Separate volumes compare separately.
        assert!(check(&data(budget - 1, "d"), &data(budget, "w")).is_err());
        assert!(check(&data(budget, "d"), &data(budget - 1, "w")).is_err());
        assert!(check(&data(budget, "d"), &data(budget, "w")).is_ok());
        // A full data volume with a short WAL volume refuses.
        assert!(check(&data(budget + 5, "d"), &data(budget - 1, "w")).is_err());

        // Same volume compares the smaller reading against the sum.
        let sum = budget * 2;
        assert!(check(&data(sum - 1, "same"), &data(sum + 10, "same")).is_err());
        assert!(check(&data(sum + 10, "same"), &data(sum - 1, "same")).is_err());
        assert!(check(&data(sum, "same"), &data(sum + 10, "same")).is_ok());
        assert!(check(&data(sum + 10, "same"), &data(sum, "same")).is_ok());

        // Invalid assumptions refuse even with plenty of free space.
        for result in [
            evaluate_volume_budget(
                &data(sum + 10, "same"),
                &data(sum + 10, "same"),
                None,
                Some(1),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            ),
            evaluate_volume_budget(
                &data(sum + 10, "same"),
                &data(sum + 10, "same"),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            ),
            evaluate_volume_budget(
                &data(sum + 10, "same"),
                &data(sum + 10, "same"),
                Some(1),
                Some(0),
                Some(0),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            ),
            evaluate_volume_budget(
                &data(sum + 10, "same"),
                &data(sum + 10, "same"),
                Some(1),
                Some(1),
                Some(-1),
                Some(0),
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            ),
        ] {
            assert!(result.is_err());
        }
        // A NULL margin cannot form the budget.
        assert!(
            evaluate_volume_budget(
                &data(sum + 10, "same"),
                &data(sum + 10, "same"),
                Some(1),
                Some(1),
                Some(0),
                None,
                Some(1),
                Some(0),
                Some(0),
                0,
                0,
            )
            .is_err()
        );

        // Rollback interleaving: the same budget is required on the next try.
        assert!(check(&data(budget - 1, "d"), &data(budget, "w")).is_err());
        assert!(check(&data(budget, "d"), &data(budget, "w")).is_ok());

        // The database path refuses before inserting a reservation, leaves the
        // reserved total alone, and passes after the sample recovers.
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 1000, 'closed', 0, 'trb62-data', 'trb62-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('trb62-data', 1, 1, clock_timestamp(), 'trb62-data'),
                    ('trb62-wal', 10000000000, 1, clock_timestamp(), 'trb62-wal')",
        )
        .await
        .expect("short data reading");
        let objects = vec![AdmissionObject {
            oid: "f".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "commit".to_owned(),
            typed_bytes: 10,
        }];
        assert!(
            admit_publication(&db, "stream", "idem-disk-1", &objects)
                .await
                .is_err()
        );
        let rows: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(rows, 0);
        db.execute_unprepared(
            "UPDATE mega2_volume_reading SET free_bytes = 10000000000 WHERE probe_id = 'trb62-data'",
        )
        .await
        .expect("healthy reading");
        assert!(
            admit_publication(&db, "stream", "idem-disk-2", &objects)
                .await
                .is_ok()
        );
    }

    #[tokio::test]
    async fn trace_typed_volume_sample() {
        use sea_orm::sqlx;

        use crate::jupiter::storage::trace_typed_storage::{AdmissionObject, admit_publication};

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 1000, 'closed', 0, 'trb65-data', 'trb65-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('trb65-data', 10000000000, 10, clock_timestamp(), 'trb65-data'),
                    ('trb65-wal', 10000000000, 10, clock_timestamp(), 'trb65-wal')",
        )
        .await
        .expect("volume readings");
        let objects = vec![AdmissionObject {
            oid: "e".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "commit".to_owned(),
            typed_bytes: 10,
        }];
        let first = admit_publication(&db, "stream", "idem-sample-1", &objects)
            .await
            .expect("fresh samples admit");
        assert_eq!(first.reserved_total, 10);

        // The next admission calls the sampler again: a changed volume id refuses.
        db.execute_unprepared(
            "UPDATE mega2_volume_reading SET volume_id = 'other' WHERE probe_id = 'trb65-wal'",
        )
        .await
        .expect("wrong volume id");
        let before: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT reserved_bytes AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("reserved")
            .expect("reserved row")
            .try_get("", "v")
            .expect("reserved");
        assert!(
            admit_publication(&db, "stream", "idem-sample-2", &objects)
                .await
                .is_err()
        );
        let after: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT reserved_bytes AS v FROM trace_typed_admission".to_owned(),
            ))
            .await
            .expect("reserved")
            .expect("reserved row")
            .try_get("", "v")
            .expect("reserved");
        assert_eq!(before, after, "a refused sample subtracts no bytes");
        assert_eq!(before, 10);

        // A stale sample refuses.
        db.execute_unprepared(
            "UPDATE mega2_volume_reading SET volume_id = probe_id,
                sampled_at = clock_timestamp() - interval '2 hours' WHERE probe_id = 'trb65-data'",
        )
        .await
        .expect("stale sample");
        db.execute_unprepared(
            "UPDATE mega2_volume_reading SET sampled_at = clock_timestamp() WHERE probe_id = 'trb65-wal'",
        )
        .await
        .expect("fresh wal");
        assert!(
            admit_publication(&db, "stream", "idem-sample-3", &objects)
                .await
                .is_err()
        );

        // The fixture and the migration share the same function body.
        let migration = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("src/jupiter/migration/m20261202_000600_trace_typed_admission.rs"),
        )
        .expect("admission migration source");
        assert!(migration.contains("mega2_volume_reading"));
        assert!(migration.contains("mega2_volume_sample"));
        assert!(
            crate::jupiter::storage::trace_typed_storage::VOLUME_SAMPLE_SQL
                .contains("mega2_volume_sample")
        );

        // A non-owner, non-superuser role succeeds with EXECUTE and SELECT,
        // then fails when either privilege is missing.
        db.execute_unprepared("DROP ROLE IF EXISTS trb65_publisher")
            .await
            .expect("drop role");
        db.execute_unprepared("CREATE ROLE trb65_publisher NOLOGIN NOSUPERUSER")
            .await
            .expect("create role");
        let schema: String = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT current_schema() AS v".to_owned(),
            ))
            .await
            .expect("schema")
            .expect("schema row")
            .try_get("", "v")
            .expect("schema name");
        db.execute_unprepared(&format!(
            "GRANT USAGE ON SCHEMA \"{schema}\" TO trb65_publisher"
        ))
        .await
        .expect("grant schema");
        db.execute_unprepared(
            "GRANT EXECUTE ON FUNCTION mega2_volume_sample(text) TO trb65_publisher;
             GRANT SELECT ON mega2_volume_reading TO trb65_publisher",
        )
        .await
        .expect("grant sample");
        let sample_sql = format!(
            "SELECT free_bytes FROM mega2_volume_sample('{0}')",
            "trb65-data"
        );
        let pool = db.get_postgres_connection_pool().clone();
        let mut connection = pool.acquire().await.expect("role connection");
        sqlx::raw_sql("BEGIN; SET LOCAL ROLE trb65_publisher")
            .execute(&mut *connection)
            .await
            .expect("role begin");
        let sample_ok = sqlx::raw_sql(sqlx::AssertSqlSafe(sample_sql.clone()))
            .execute(&mut *connection)
            .await;
        assert!(sample_ok.is_ok(), "role with EXECUTE and SELECT samples");
        sqlx::raw_sql("ROLLBACK")
            .execute(&mut *connection)
            .await
            .expect("role rollback");
        db.execute_unprepared("REVOKE SELECT ON mega2_volume_reading FROM trb65_publisher")
            .await
            .expect("revoke select");
        sqlx::raw_sql("BEGIN; SET LOCAL ROLE trb65_publisher")
            .execute(&mut *connection)
            .await
            .expect("role begin 2");
        let sample_no_select = sqlx::raw_sql(sqlx::AssertSqlSafe(sample_sql.clone()))
            .execute(&mut *connection)
            .await;
        assert!(sample_no_select.is_err(), "missing SELECT refuses");
        sqlx::raw_sql("ROLLBACK")
            .execute(&mut *connection)
            .await
            .expect("role rollback 2");
        db.execute_unprepared(
            "GRANT SELECT ON mega2_volume_reading TO trb65_publisher;
             REVOKE EXECUTE ON FUNCTION mega2_volume_sample(text) FROM trb65_publisher",
        )
        .await
        .expect("revoke execute");
        sqlx::raw_sql("BEGIN; SET LOCAL ROLE trb65_publisher")
            .execute(&mut *connection)
            .await
            .expect("role begin 3");
        let sample_no_execute = sqlx::raw_sql(sqlx::AssertSqlSafe(sample_sql))
            .execute(&mut *connection)
            .await;
        assert!(sample_no_execute.is_err(), "missing EXECUTE refuses");
        sqlx::raw_sql("ROLLBACK")
            .execute(&mut *connection)
            .await
            .expect("role rollback 3");
        drop(connection);

        // A missing function refuses the admission.
        db.execute_unprepared("DROP FUNCTION mega2_volume_sample(text)")
            .await
            .expect("drop function");
        let missing = admit_publication(&db, "stream", "idem-sample-4", &objects).await;
        assert!(matches!(
            missing,
            Err(MegaError::Traces(
                crate::common::errors::TracesError::AdmissionRejected
            ))
        ));
    }

    #[tokio::test]
    async fn trace_typed_publish_admission() {
        use crate::jupiter::storage::trace_typed_storage::{
            AdmissionObject, admit_publication, evaluate_admission,
        };

        // Gate and limit predicates, including a closed gate that never reads
        // the archive view and an open gate whose view is unavailable.
        assert!(evaluate_admission(Some("closed"), None, 50, Some(100), 20, None).is_ok());
        assert!(evaluate_admission(Some("open"), Some(5), 0, Some(100), 0, Some(6)).is_err());
        assert!(evaluate_admission(Some("open"), Some(5), 0, Some(100), 0, None).is_err());
        assert!(evaluate_admission(Some("open"), Some(5), 90, Some(100), 20, Some(0)).is_err());
        assert!(evaluate_admission(Some("open"), Some(5), 50, Some(100), 20, Some(5)).is_ok());
        assert!(evaluate_admission(None, None, 0, Some(100), 0, Some(0)).is_err());

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");

        // Only TypedV2 on active storage enters the gate.
        for (mode, state, enters) in [
            (TypedWriteMode::TypedV2, "legacy", false),
            (TypedWriteMode::TypedV2, "importing", false),
            (TypedWriteMode::TypedV2, "ready", false),
            (TypedWriteMode::TypedV2, "active", true),
            (TypedWriteMode::LegacyOnly, "legacy", false),
            (TypedWriteMode::LegacyOnly, "active", false),
        ] {
            db.execute_unprepared(&format!(
                "UPDATE trace_storage_state SET state = '{state}' WHERE singleton"
            ))
            .await
            .expect("state");
            let route = typed_write_route(&db, mode).await;
            let route = match route {
                Ok(route) => route,
                Err(_) => {
                    assert!(!enters, "{mode:?} {state}");
                    continue;
                }
            };
            assert_eq!(
                route == TypedWriteRoute::TypedPrewrite,
                enters,
                "{mode:?} {state}"
            );
        }
        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");

        // Missing singleton refuses before any object write.
        let objects = vec![AdmissionObject {
            oid: "a".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "commit".to_owned(),
            typed_bytes: 10,
        }];
        let error = admit_publication(&db, "stream", "idem-missing", &objects)
            .await
            .expect_err("missing admission row");
        assert!(matches!(
            error,
            MegaError::Traces(crate::common::errors::TracesError::AdmissionRejected)
        ));

        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 100, 'closed', 50, 'trb49-data', 'trb49-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('trb49-data', 10000000000, 1, clock_timestamp(), 'trb49-data'),
                    ('trb49-wal', 10000000000, 1, clock_timestamp(), 'trb49-wal')",
        )
        .await
        .expect("volume readings");

        // The reservation pushes the total over the limit: no write happens.
        let written = std::cell::Cell::new(false);
        let over = vec![AdmissionObject {
            oid: "b".repeat(40),
            hash_kind: "sha1".to_owned(),
            object_type: "tree".to_owned(),
            typed_bytes: 60,
        }];
        let result: Result<(), MegaError> = async {
            admit_publication(&db, "stream", "idem-over", &over).await?;
            written.set(true);
            Ok(())
        }
        .await;
        assert!(result.is_err());
        assert!(!written.get(), "rejected admission did not write");
        let rows: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(rows, 0);

        // Blob bodies count zero; a fitting commit is admitted and written.
        let fitting = vec![
            AdmissionObject {
                oid: "c".repeat(40),
                hash_kind: "sha1".to_owned(),
                object_type: "commit".to_owned(),
                typed_bytes: 40,
            },
            AdmissionObject {
                oid: "d".repeat(40),
                hash_kind: "sha1".to_owned(),
                object_type: "blob".to_owned(),
                typed_bytes: 9_999,
            },
        ];
        let written = std::cell::Cell::new(false);
        let admission = admit_publication(&db, "stream", "idem-fitting", &fitting)
            .await
            .expect("admitted");
        written.set(true);
        assert!(written.get());
        assert_eq!(admission.reserved_total, 90);
        assert_eq!(admission.reservation_ids.len(), 2);

        // A held singleton makes the short admission transaction time out and
        // rolls back only that transaction.
        db.execute_unprepared(
            "UPDATE trace_typed_admission SET reserved_bytes = 0 WHERE singleton",
        )
        .await
        .expect("reset reserved");
        db.execute_unprepared("DELETE FROM trace_typed_reservation")
            .await
            .expect("reset reservations");
        let holder = db.begin().await.expect("holder txn");
        holder
            .execute_unprepared("SELECT * FROM trace_typed_admission FOR UPDATE")
            .await
            .expect("hold singleton");
        let blocked = admit_publication(&db, "stream", "idem-timeout", &objects).await;
        assert!(blocked.is_err());
        let rows: i64 = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation".to_owned(),
            ))
            .await
            .expect("count")
            .expect("count row")
            .try_get("", "v")
            .expect("count");
        assert_eq!(rows, 0);
        holder.rollback().await.expect("rollback holder");
    }

    #[tokio::test]
    async fn trace_typed_writer_state_routing() {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        let set_state = |state: &'static str| {
            let db = db.clone();
            async move {
                db.execute_unprepared(&format!(
                    "UPDATE trace_storage_state SET state = '{state}' WHERE singleton"
                ))
                .await
                .expect("set storage state");
            }
        };

        for state in ["legacy", "importing", "ready", "active"] {
            set_state(state).await;
            let legacy = std::cell::Cell::new(0_u32);
            let typed = std::cell::Cell::new(0_u32);
            let route = route_prepared_write(
                &db,
                TypedWriteMode::LegacyOnly,
                || async {
                    legacy.set(legacy.get() + 1);
                    Ok(())
                },
                || async {
                    typed.set(typed.get() + 1);
                    Ok(())
                },
            )
            .await;
            if state == "active" {
                let error = route.expect_err("LegacyOnly active");
                assert!(matches!(
                    error,
                    MegaError::Traces(crate::common::errors::TracesError::StorageStateConflict)
                ));
                assert_eq!(legacy.get(), 0, "active refuses before put_raw");
                assert_eq!(typed.get(), 0);
                continue;
            }
            assert_eq!(route.expect("legacy route"), TypedWriteRoute::Legacy);
            assert_eq!(legacy.get(), 1);
            assert_eq!(typed.get(), 0);
        }

        set_state("legacy").await;
        let legacy = std::cell::Cell::new(0_u32);
        let typed = std::cell::Cell::new(0_u32);
        let route = route_prepared_write(
            &db,
            TypedWriteMode::TypedV2,
            || async {
                legacy.set(legacy.get() + 1);
                Ok(())
            },
            || async {
                typed.set(typed.get() + 1);
                Ok(())
            },
        )
        .await
        .expect("typed legacy route");
        assert_eq!(route, TypedWriteRoute::Legacy);
        assert_eq!((legacy.get(), typed.get()), (1, 0));

        set_state("active").await;
        let legacy = std::cell::Cell::new(0_u32);
        let typed = std::cell::Cell::new(0_u32);
        let route = route_prepared_write(
            &db,
            TypedWriteMode::TypedV2,
            || async {
                legacy.set(legacy.get() + 1);
                Ok(())
            },
            || async {
                typed.set(typed.get() + 1);
                Ok(())
            },
        )
        .await
        .expect("typed active route");
        assert_eq!(route, TypedWriteRoute::TypedPrewrite);
        assert_eq!((legacy.get(), typed.get()), (0, 1));

        for state in ["importing", "ready"] {
            set_state(state).await;
            let typed = std::cell::Cell::new(0_u32);
            let route = route_prepared_write(
                &db,
                TypedWriteMode::TypedV2,
                || async { Ok(()) },
                || async {
                    typed.set(typed.get() + 1);
                    Ok(())
                },
            )
            .await
            .expect("typed non-active route");
            assert_eq!(route, TypedWriteRoute::NotActive);
            assert_eq!(typed.get(), 0, "no typed prewrite in {state}");
        }

        assert!(route_matches_transaction(
            TypedWriteRoute::TypedPrewrite,
            "active"
        ));
        assert!(!route_matches_transaction(
            TypedWriteRoute::TypedPrewrite,
            "legacy"
        ));
        assert!(route_matches_transaction(TypedWriteRoute::Legacy, "legacy"));
        assert!(!route_matches_transaction(
            TypedWriteRoute::Legacy,
            "active"
        ));

        // LegacyOnly never sets the typed-v2 mark in any storage state.
        for state in ["legacy", "importing", "ready", "active"] {
            set_state(state).await;
            let txn = db.begin().await.expect("txn");
            mark_typed_v2_at_transaction_start(&txn, TypedWriteMode::LegacyOnly)
                .await
                .expect("legacy marker");
            let mark: Option<String> = txn
                .query_one_raw(Statement::from_string(
                    DatabaseBackend::Postgres,
                    "SELECT pg_catalog.current_setting('mega2.typed_write', true) AS v".to_owned(),
                ))
                .await
                .expect("mark query")
                .expect("mark row")
                .try_get::<Option<String>>("", "v")
                .expect("mark");
            assert!(mark.is_none(), "{state} set {mark:?}");
            txn.rollback().await.expect("rollback");
        }
        set_state("active").await;
        let txn = db.begin().await.expect("typed txn");
        mark_typed_v2_at_transaction_start(&txn, TypedWriteMode::TypedV2)
            .await
            .expect("typed marker");
        let mark: Option<String> = txn
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT pg_catalog.current_setting('mega2.typed_write', true) AS v".to_owned(),
            ))
            .await
            .expect("mark query")
            .expect("mark row")
            .try_get::<Option<String>>("", "v")
            .expect("mark");
        assert_eq!(mark.as_deref(), Some("typed-v2"));
        txn.rollback().await.expect("rollback");
    }

    #[test]
    fn trace_typed_publisher_constructor_mode() {
        let store = crate::jupiter::storage::object_storage::mock_object_storage();
        let default = TracePublishService::new(store.clone());
        assert_eq!(default.write_mode(), TypedWriteMode::LegacyOnly);
        let explicit =
            TracePublishService::with_typed_write_mode(store.clone(), TypedWriteMode::TypedV2);
        assert_eq!(explicit.write_mode(), TypedWriteMode::TypedV2);
        let production = TracePublishService::production(store);
        assert_eq!(production.write_mode(), PRODUCTION_TYPED_WRITE_MODE);
    }

    impl crate::ceres::traces::publication::tests::Fixture {
        async fn prepare_validated(
            &self,
            db: &DatabaseConnection,
            store: &MegaObjectStorageWrapper,
            stream: &str,
            tip: &str,
            key: &str,
            included: Option<&[String]>,
        ) -> Result<CheckpointValidatedPublication, MegaError> {
            let old = trace_stream::Entity::find_by_id(stream)
                .one(db)
                .await?
                .and_then(|stream| stream.tip_oid)
                .map_or(ExpectedOldTip::Absent, ExpectedOldTip::At);
            let facts = crate::ceres::traces::publication::prepare(
                db,
                &super::super::trace_object_service::TraceObjectService::new(store.clone()),
                self.decoded(included).await,
                crate::ceres::traces::publication::PublicationProposal {
                    stream_id: stream.to_owned(),
                    expected_old_tip: old,
                    new_tip: tip.to_owned(),
                    ref_names: vec![TRACES_REF.into()],
                    delete: false,
                    idempotency_key: key.to_owned(),
                },
            )
            .await?;
            crate::ceres::traces::checkpoint_history::validate_checkpoint_history(facts).await
        }
    }

    fn prepared_authority<'a>(
        scope: &'a Scope,
        token: &'a crate::config::PushTokenConfig,
    ) -> PublishAuthority<'a> {
        PublishAuthority {
            caller: crate::ceres::traces::auth::TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token,
            },
            principal_id: &scope.principal_id,
            target_id: &scope.target_id,
            authorized_path: &scope.path,
            expected_generation: 1,
            policy: None,
        }
    }

    #[tokio::test]
    async fn trace_typed_publish_guards() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};

        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service =
            TracePublishService::with_typed_write_mode(store.clone(), TypedWriteMode::TypedV2);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let scope = stream_with_hash(&db, fixture.hash_kind()).await;
        let token = token(&scope);
        let authority = prepared_authority(&scope, &token);
        let (root, _) = fixture.capture(br#"{"schema_version":2}"#);
        let tip = fixture.commit(&root, None);
        let key = Uuid::new_v4().to_string();
        let prepared = fixture
            .prepare_validated(&db, &store, &scope.stream_id, &tip, &key, None)
            .await
            .expect("prepared publication");

        db.execute_unprepared("UPDATE trace_storage_state SET state = 'active' WHERE singleton")
            .await
            .expect("active");
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_byte_limit, archive_gate, reserved_bytes,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes,
                data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 1000000, 'closed', 0, 'guard-data', 'guard-wal', 3600,
                1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        db.execute_unprepared(
            "INSERT INTO mega2_volume_reading (probe_id, free_bytes, used_bytes, sampled_at, volume_id)
             VALUES ('guard-data', 100000000000, 1, clock_timestamp(), 'guard-data'),
                    ('guard-wal', 100000000000, 1, clock_timestamp(), 'guard-wal')",
        )
        .await
        .expect("readings");

        let published = service
            .publish_prepared(&db, &prepared, &authority)
            .await
            .expect("typed publish");
        assert_eq!(published.new_tip, tip);
        assert!(!published.idempotent);

        // Commit and tree typed rows carry exact raw bytes; the blob witness
        // carries no raw bytes and its body stays at the stream key.
        for (oid, object_type, raw) in &fixture.objects {
            if !prepared.update().object_oids.contains(oid) {
                continue;
            }
            let row = crate::jupiter::storage::trace_typed_storage::read_git_object(
                &db,
                &scope.stream_id,
                fixture.hash_kind(),
                oid,
            )
            .await
            .expect("typed read")
            .expect("typed row");
            assert_eq!(&row.object_type, object_type);
            let stored = crate::jupiter::storage::trace_object_storage::get_raw(
                &store,
                &scope.stream_id,
                fixture.hash_kind(),
                oid,
            )
            .await
            .expect("object read");
            if object_type == "blob" {
                assert!(row.raw_bytes.is_none());
                assert_eq!(stored.as_deref(), Some(raw.as_slice()));
            } else {
                assert_eq!(row.raw_bytes.as_deref(), Some(raw.as_slice()));
                assert!(stored.is_none(), "commit/tree has no final object key");
            }
        }

        // A retry at the same tip is idempotent and writes no second membership.
        let again = service
            .publish_prepared(&db, &prepared, &authority)
            .await
            .expect("idempotent retry");
        assert!(again.idempotent);
        let membership: i64 = db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT count(*)::bigint AS v FROM trace_object WHERE stream_id = $1",
                [sea_orm::Value::from(scope.stream_id.clone())],
            ))
            .await
            .expect("membership count")
            .expect("membership row")
            .try_get("", "v")
            .expect("membership");
        assert_eq!(membership, prepared.update().object_oids.len() as i64);

        // Without the admission row the retry is refused before membership.
        db.execute_unprepared("DELETE FROM trace_typed_admission")
            .await
            .expect("remove admission");
        assert!(
            service
                .publish_prepared(&db, &prepared, &authority)
                .await
                .is_err()
        );
        let tip_row = crate::callisto::trace_stream::Entity::find_by_id(scope.stream_id.clone())
            .one(&db)
            .await
            .expect("stream")
            .expect("stream row")
            .tip_oid;
        assert_eq!(tip_row.as_deref(), Some(tip.as_str()));
    }

    #[tokio::test]
    async fn trace_typed_publish_witness() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};

        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        let mut fixture = Fixture::new(HashKind::Sha1);
        let scope = stream_with_hash(&db, fixture.hash_kind()).await;
        let (root, _) = fixture.capture(br#"{"schema_version":2}"#);
        let tip = fixture.commit(&root, None);
        let key = Uuid::new_v4().to_string();
        let prepared = fixture
            .prepare_validated(&db, &store, &scope.stream_id, &tip, &key, None)
            .await
            .expect("prepared publication");
        let typed = service
            .prewrite_prepared(&prepared)
            .await
            .expect("prewrite");
        assert!(!typed.is_empty());

        let mut blobs = 0;
        for (oid, object_type, raw) in &fixture.objects {
            let kind = fixture.hash_kind();
            let stored = crate::jupiter::storage::trace_object_storage::get_raw(
                &store,
                &scope.stream_id,
                kind,
                oid,
            )
            .await
            .expect("read back");
            if object_type == "blob" {
                assert_eq!(
                    stored.as_deref(),
                    Some(raw.as_slice()),
                    "blob body is at the final stream key"
                );
                blobs += 1;
            } else {
                assert!(stored.is_none(), "commit and tree do not get a key");
                assert!(typed.iter().any(|(typed_oid, _, typed_type, typed_raw)| {
                    typed_oid == oid && typed_type == object_type && typed_raw == raw
                }));
            }
        }
        assert!(blobs > 0, "the fixture publishes at least one blob");
    }

    #[tokio::test]
    async fn prepared_publication_atomic_real_local_both_hashes_retry_and_closure() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let mut fixture = Fixture::new(kind);
            let scope = stream_with_hash(&db, fixture.hash_kind()).await;
            let token = token(&scope);
            let authority = prepared_authority(&scope, &token);
            let (root, _) = fixture.capture(br#"{"schema_version":2}"#);
            let first = fixture.commit(&root, None);
            let extra = fixture.object("blob", b"extra unpublished pack object");
            let key = Uuid::new_v4().to_string();
            let prepared = fixture
                .prepare_validated(&db, &store, &scope.stream_id, &first, &key, None)
                .await
                .unwrap();
            let published = service
                .publish_prepared(&db, &prepared, &authority)
                .await
                .unwrap();
            assert_eq!(published.new_tip, first);
            assert_eq!(
                published.schema,
                trace_stream_storage::SchemaDisposition::Supported
            );
            assert!(!published.idempotent);
            assert!(
                service
                    .publish_prepared(&db, &prepared, &authority)
                    .await
                    .unwrap()
                    .idempotent
            );
            let replay = fixture
                .prepare_validated(&db, &store, &scope.stream_id, &first, &key, None)
                .await
                .unwrap();
            assert!(replay.update().commits.is_empty());
            assert!(
                service
                    .publish_prepared(&db, &replay, &authority)
                    .await
                    .unwrap()
                    .idempotent
            );
            assert!(
                trace_object::Entity::find()
                    .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                    .filter(trace_object::Column::Oid.eq(&extra))
                    .one(&db)
                    .await
                    .unwrap()
                    .is_none()
            );
            let second = fixture.commit(&root, Some(&first));
            let prepared = fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &second,
                    &Uuid::new_v4().to_string(),
                    Some(std::slice::from_ref(&second)),
                )
                .await
                .unwrap();
            assert_eq!(prepared.update().object_oids, std::slice::from_ref(&second));
            assert_eq!(prepared.update().commits[0].parents, [first.as_str()]);
            service
                .publish_prepared(&db, &prepared, &authority)
                .await
                .unwrap();
            assert_eq!(
                trace_stream::Entity::find_by_id(&scope.stream_id)
                    .one(&db)
                    .await
                    .unwrap()
                    .unwrap()
                    .tip_oid,
                Some(second)
            );
            assert_eq!(
                crate::callisto::trace_ref_update::Entity::find()
                    .filter(
                        crate::callisto::trace_ref_update::Column::StreamId.eq(&scope.stream_id)
                    )
                    .count(&db)
                    .await
                    .unwrap(),
                2
            );
        }
    }

    #[tokio::test]
    async fn prepared_publication_final_list_defense_and_intermediate_facts() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::{
            checkpoint_history::validate_checkpoint_history,
            publication::{
                self, PublicationProposal,
                tests::{Fixture, local_store},
            },
        };
        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        let scope = stream(&db).await;
        let token = token(&scope);
        let authority = prepared_authority(&scope, &token);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let (root, leaf) = fixture.capture(br#"{"schema_version":2}"#);
        let first = fixture.commit(&root, None);
        let prepared = fixture
            .prepare_validated(
                &db,
                &store,
                &scope.stream_id,
                &first,
                "prepared-first",
                None,
            )
            .await
            .unwrap();
        service
            .publish_prepared(&db, &prepared, &authority)
            .await
            .unwrap();
        let (changed_root, changed_leaf) =
            fixture.capture(br#"{"schema_version":2,"changed":true}"#);
        let changed = fixture.commit(&changed_root, Some(&first));
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &changed,
                    "changed-final",
                    None
                )
                .await
                .is_err()
        );
        let empty = fixture.tree(&[]);
        let deleted = fixture.commit(&empty, Some(&first));
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &deleted,
                    "deleted-final",
                    None
                )
                .await
                .is_err()
        );
        let restored = fixture.commit(&root, Some(&changed));
        let facts = publication::prepare(
            &db,
            &super::super::trace_object_service::TraceObjectService::new(store.clone()),
            fixture.decoded(None).await,
            PublicationProposal {
                stream_id: scope.stream_id.clone(),
                expected_old_tip: ExpectedOldTip::At(first.clone()),
                new_tip: restored,
                ref_names: vec![TRACES_REF.into()],
                delete: false,
                idempotency_key: "restored-final".into(),
            },
        )
        .await
        .unwrap();
        assert_eq!(facts.commits().len(), 2);
        assert_eq!(
            facts
                .checkpoints(facts.commits()[0].tree())
                .unwrap()
                .get("abcd")
                .unwrap()
                .unwrap()
                .original_tree,
            changed_leaf
        );
        assert_eq!(
            facts
                .final_checkpoints()
                .unwrap()
                .get("abcd")
                .unwrap()
                .unwrap()
                .original_tree,
            leaf
        );
        assert!(validate_checkpoint_history(facts).await.is_err());
        assert_eq!(
            trace_stream::Entity::find_by_id(&scope.stream_id)
                .one(&db)
                .await
                .unwrap()
                .unwrap()
                .tip_oid
                .as_deref(),
            Some(first.as_str())
        );
        assert!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                .filter(trace_object::Column::Oid.eq(&changed))
                .one(&db)
                .await
                .unwrap()
                .is_none()
        );
    }

    #[tokio::test]
    async fn prepared_publication_rechecks_expected_old_and_live_authority() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::{
            self, PublicationProposal,
            tests::{Fixture, local_store},
        };
        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        let scope = stream(&db).await;
        let token = token(&scope);
        let authority = prepared_authority(&scope, &token);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let tree = fixture.tree(&[]);
        let first = fixture.commit(&tree, None);
        let prepared = publication::prepare(
            &db,
            &super::super::trace_object_service::TraceObjectService::new(store.clone()),
            fixture.decoded(None).await,
            PublicationProposal {
                stream_id: scope.stream_id.clone(),
                expected_old_tip: ExpectedOldTip::At("a".repeat(40)),
                new_tip: first.clone(),
                ref_names: vec![TRACES_REF.into()],
                delete: false,
                idempotency_key: "wrong-expected-old".into(),
            },
        )
        .await;
        assert!(matches!(
            prepared,
            Err(MegaError::Traces(
                crate::common::errors::TracesError::ObjectIntegrity
            ))
        ));
        let prepared = fixture
            .prepare_validated(
                &db,
                &store,
                &scope.stream_id,
                &first,
                "retired-before-publish",
                None,
            )
            .await
            .unwrap();
        crate::callisto::trace_credential_binding::Entity::update_many()
            .col_expr(
                crate::callisto::trace_credential_binding::Column::RetiredAt,
                sea_orm::sea_query::Expr::value(chrono::Utc::now().fixed_offset()),
            )
            .filter(
                crate::callisto::trace_credential_binding::Column::CredentialId
                    .eq(&scope.credential_id),
            )
            .exec(&db)
            .await
            .unwrap();
        assert!(
            service
                .publish_prepared(&db, &prepared, &authority)
                .await
                .is_err()
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                .count(&db)
                .await
                .unwrap(),
            0
        );
        assert_eq!(
            crate::callisto::trace_ref_update::Entity::find()
                .filter(crate::callisto::trace_ref_update::Column::StreamId.eq(&scope.stream_id))
                .count(&db)
                .await
                .unwrap(),
            0
        );
        assert!(
            trace_stream::Entity::find_by_id(&scope.stream_id)
                .one(&db)
                .await
                .unwrap()
                .unwrap()
                .tip_oid
                .is_none()
        );
    }

    #[tokio::test]
    async fn prepared_publication_first_scope_preserves_atomic_target_binding() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::{
            auth::TracesCaller,
            publication::tests::{Fixture, local_store},
        };
        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let mono = mono(&db);
        seed_root(&mono, &["proj", "other"]).await;
        let config = crate::config::MonoConfig::default();
        let service = TracePublishService::new(store.clone());
        let scope = first_scope(&db).await;
        let token = crate::config::PushTokenConfig {
            name: scope.credential_id.clone(),
            token: "synthetic-secret".into(),
            paths: Some(vec!["/proj".into(), "/other".into()]),
        };
        let authority = PublishAuthority {
            caller: TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token: &token,
            },
            principal_id: &scope.principal_id,
            target_id: "",
            authorized_path: "/proj",
            expected_generation: 1,
            policy: None,
        };
        let facts = ScopeFacts {
            stream_id: &scope.stream_id,
            principal_id: &scope.principal_id,
            target_id: "",
            source_repo_id: "source-opaque",
            epoch_id: &scope.epoch_id,
            hash_kind: "sha1",
        };
        let mut fixture = Fixture::new(HashKind::Sha1);
        let empty = fixture.tree(&[]);
        let empty_tip = fixture.commit(&empty, None);
        let (tree, first_leaf) = fixture.capture(br#"{"schema_version":2}"#);
        let tip = fixture.commit(&tree, None);
        for deletion in [false, true] {
            let changed_tree = if deletion {
                empty.clone()
            } else {
                fixture.capture(br#"{"schema_version":2,"changed":true}"#).0
            };
            let changed = fixture.commit(&changed_tree, Some(&tip));
            let restored = fixture.commit(&tree, Some(&changed));
            let before = history_snapshot(&db).await;
            let rejected = async {
                let prepared = fixture
                    .prepare_validated(
                        &db,
                        &store,
                        &scope.stream_id,
                        &restored,
                        &format!("first-scope-invalid-{deletion}"),
                        None,
                    )
                    .await?;
                let request = PreparedScopeRequest {
                    path: "/proj",
                    facts: &facts,
                    prepared: &prepared,
                    authority: &authority,
                };
                service
                    .publish_prepared_first_scope(&config, &db, &mono, &request)
                    .await
            }
            .await;
            assert!(matches!(
                rejected,
                Err(MegaError::Traces(
                    crate::common::errors::TracesError::ObjectIntegrity
                ))
            ));
            assert_eq!(history_snapshot(&db).await, before);
            assert!(
                trace_stream::Entity::find_by_id(&scope.stream_id)
                    .one(&db)
                    .await
                    .unwrap()
                    .is_none()
            );
            assert_eq!(
                trace_target::Entity::find()
                    .filter(trace_target::Column::ProjectPath.eq("/proj"))
                    .count(&db)
                    .await
                    .unwrap(),
                0
            );
            for oid in [&changed, &restored] {
                assert!(
                    trace_object_storage::get_raw(&store, &scope.stream_id, "sha1", oid)
                        .await
                        .unwrap()
                        .is_none()
                );
            }
        }
        let prepared = fixture
            .prepare_validated(
                &db,
                &store,
                &scope.stream_id,
                &tip,
                "prepared-first-scope",
                None,
            )
            .await
            .unwrap();
        let request = PreparedScopeRequest {
            path: "/proj",
            facts: &facts,
            prepared: &prepared,
            authority: &authority,
        };
        service
            .publish_prepared_first_scope(&config, &db, &mono, &request)
            .await
            .unwrap();
        assert_eq!(
            trace_target::Entity::find()
                .filter(trace_target::Column::ProjectPath.eq("/proj"))
                .count(&db)
                .await
                .unwrap(),
            1
        );
        let checkpoints = crate::callisto::trace_checkpoint::Entity::find()
            .filter(crate::callisto::trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
            .all(&db)
            .await
            .unwrap();
        assert_eq!(checkpoints.len(), 1);
        assert_eq!(checkpoints[0].checkpoint_key, "abcd");
        assert_eq!(checkpoints[0].original_tree, first_leaf);
        let other_id = Uuid::new_v4().to_string();
        let other_epoch = Uuid::new_v4().to_string();
        let facts = ScopeFacts {
            stream_id: &other_id,
            epoch_id: &other_epoch,
            ..facts
        };
        let stale = PublishAuthority {
            authorized_path: "/other",
            expected_generation: 99,
            ..authority
        };
        let prepared = fixture
            .prepare_validated(
                &db,
                &store,
                &other_id,
                &empty_tip,
                "prepared-stale-binding",
                None,
            )
            .await
            .unwrap();
        let request = PreparedScopeRequest {
            path: "/other",
            facts: &facts,
            prepared: &prepared,
            authority: &stale,
        };
        assert!(
            service
                .publish_prepared_first_scope(&config, &db, &mono, &request)
                .await
                .is_err()
        );
        assert_eq!(
            trace_target::Entity::find()
                .filter(trace_target::Column::ProjectPath.eq("/other"))
                .count(&db)
                .await
                .unwrap(),
            0
        );
        assert!(
            trace_stream::Entity::find_by_id(&other_id)
                .one(&db)
                .await
                .unwrap()
                .is_none()
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&other_id))
                .count(&db)
                .await
                .unwrap(),
            0
        );
    }

    #[tokio::test]
    async fn prepared_publication_rejects_other_stream_invisible_and_corrupt_old_objects() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_database, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let scope = stream(&db).await;
        let other = stream(&db).await;
        let mut fixture = Fixture::new(HashKind::Sha1);
        let tree = fixture.tree(&[]);
        let first = fixture.commit(&tree, None);
        let second = fixture.commit(&tree, Some(&first));
        let raw = &fixture
            .objects
            .iter()
            .find(|(oid, _, _)| oid == &first)
            .unwrap()
            .2;
        trace_object_storage::put_raw(&store, &scope.stream_id, "sha1", &first, raw)
            .await
            .unwrap();
        let membership = |stream_id: &str, visible| trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.into()),
            hash_kind: Set("sha1".into()),
            oid: Set(first.clone()),
            visible: Set(visible),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        };
        membership(&other.stream_id, true)
            .insert(&db)
            .await
            .unwrap();
        let included = [tree.clone(), second.clone()];
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &second,
                    "other-stream",
                    Some(&included)
                )
                .await
                .is_err()
        );
        let row = membership(&scope.stream_id, false)
            .insert(&db)
            .await
            .unwrap();
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &second,
                    "invisible",
                    Some(&included)
                )
                .await
                .is_err()
        );
        trace_object::Entity::update_many()
            .col_expr(
                trace_object::Column::Visible,
                sea_orm::sea_query::Expr::value(true),
            )
            .filter(trace_object::Column::Id.eq(&row.id))
            .exec(&db)
            .await
            .unwrap();
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &second,
                    "qualified",
                    Some(&included)
                )
                .await
                .is_ok()
        );
        // Deliberately corrupt the fixture's backend outside the immutable API;
        // published membership alone must not authenticate these bytes.
        let key = trace_object_storage::object_key(&scope.stream_id, "sha1", &first).unwrap();
        store.inner.delete(&key).await.unwrap();
        trace_object_storage::put_raw(
            &store,
            &scope.stream_id,
            "sha1",
            &first,
            b"corrupt stored bytes",
        )
        .await
        .unwrap();
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &second,
                    "corrupt",
                    Some(&included)
                )
                .await
                .is_err()
        );
        // The old DTO primitive could publish a commit without its tree.
        // A visible row therefore is not a historical transitive-closure seal.
        let missing_tree = "f".repeat(40);
        let legacy = fixture.commit(&missing_tree, None);
        let legacy_bytes = &fixture
            .objects
            .iter()
            .find(|(oid, _, _)| oid == &legacy)
            .unwrap()
            .2;
        let legacy_request = request(
            &scope.stream_id,
            &legacy,
            Vec::new(),
            "legacy-open-closure",
            legacy_bytes,
        );
        let service = TracePublishService::new(store.clone());
        publish(&service, &db, &scope, &legacy_request)
            .await
            .unwrap();
        let child = fixture.commit(&tree, Some(&legacy));
        assert!(
            fixture
                .prepare_validated(
                    &db,
                    &store,
                    &scope.stream_id,
                    &child,
                    "unsealed-old-closure",
                    Some(&[tree.clone(), child.clone()])
                )
                .await
                .is_err(),
            "a qualified old commit still needs its referenced tree"
        );
    }

    #[tokio::test]
    async fn prepared_publication_database_failure_is_static() {
        use git_internal::hash::HashKind;
        use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_database, db) = open_db().await;
        let (_observer_directory, observer) = open_db().await;
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT current_database() AS name",
            ))
            .await
            .unwrap()
            .unwrap();
        let database_name: String = row.try_get("", "name").unwrap();
        let (_backend, store) = local_store().await;
        let scope = stream(&db).await;
        let token = token(&scope);
        let authority = prepared_authority(&scope, &token);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let tree = fixture.tree(&[]);
        let tip = fixture.commit(&tree, None);
        let prepared = fixture
            .prepare_validated(&db, &store, &scope.stream_id, &tip, "closed-db", None)
            .await
            .unwrap();
        db.clone().close().await.unwrap();
        let result = TracePublishService::new(store)
            .publish_prepared(&db, &prepared, &authority)
            .await;
        assert!(matches!(
            result,
            Err(MegaError::Traces(
                crate::common::errors::TracesError::QueryTimeout
            ))
        ));
        drop(db);
        assert!(
            observer
                .query_one_raw(Statement::from_sql_and_values(
                    DatabaseBackend::Postgres,
                    "SELECT 1 FROM pg_database WHERE datname = $1",
                    [database_name.into()],
                ))
                .await
                .unwrap()
                .is_none(),
            "closed test pool's final owner drops its actual database"
        );
    }

    const OID_A: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const OID_B: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    async fn history_table_snapshot<E>(db: &DatabaseConnection) -> Vec<String>
    where
        E: EntityTrait,
        E::Model: serde::Serialize,
    {
        let mut rows: Vec<_> = E::find()
            .all(db)
            .await
            .unwrap()
            .iter()
            .map(|row| serde_json::to_string(row).unwrap())
            .collect();
        rows.sort();
        rows
    }

    async fn history_snapshot(db: &DatabaseConnection) -> Vec<Vec<String>> {
        use crate::callisto;
        vec![
            history_table_snapshot::<callisto::trace_principal::Entity>(db).await,
            history_table_snapshot::<callisto::trace_credential_binding::Entity>(db).await,
            history_table_snapshot::<callisto::trace_target::Entity>(db).await,
            history_table_snapshot::<callisto::trace_stream::Entity>(db).await,
            history_table_snapshot::<callisto::trace_checkpoint::Entity>(db).await,
            history_table_snapshot::<callisto::trace_object::Entity>(db).await,
            history_table_snapshot::<callisto::trace_ref_update::Entity>(db).await,
            history_table_snapshot::<callisto::trace_session::Entity>(db).await,
            history_table_snapshot::<callisto::trace_fragment::Entity>(db).await,
            history_table_snapshot::<callisto::trace_resource::Entity>(db).await,
            history_table_snapshot::<callisto::trace_code_link::Entity>(db).await,
            history_table_snapshot::<callisto::trace_ingest_attempt::Entity>(db).await,
            history_table_snapshot::<callisto::mega_refs::Entity>(db).await,
        ]
    }

    fn history_proposal(
        scope: &Scope,
        tip: &str,
        old: ExpectedOldTip,
        key: &str,
    ) -> crate::ceres::traces::publication::PublicationProposal {
        crate::ceres::traces::publication::PublicationProposal {
            stream_id: scope.stream_id.clone(),
            expected_old_tip: old,
            new_tip: tip.to_owned(),
            ref_names: vec![TRACES_REF.into()],
            delete: false,
            idempotency_key: format!("{}:{key}", scope.stream_id),
        }
    }

    async fn history_prepared(
        fixture: &crate::ceres::traces::publication::tests::Fixture,
        db: &DatabaseConnection,
        store: &MegaObjectStorageWrapper,
        proposal: crate::ceres::traces::publication::PublicationProposal,
        included: Option<&[String]>,
    ) -> Result<CheckpointValidatedPublication, MegaError> {
        let raw = crate::ceres::traces::publication::prepare(
            db,
            &super::super::trace_object_service::TraceObjectService::new(store.clone()),
            fixture.decoded(included).await,
            proposal,
        )
        .await?;
        crate::ceres::traces::checkpoint_history::validate_checkpoint_history(raw).await
    }

    #[tokio::test]
    async fn checkpoint_history_publication_rejects_mutation_and_deletion_without_partial_rows() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_directory, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            for existing in [false, true] {
                for deletion in [false, true] {
                    let mut fixture = Fixture::new(kind);
                    let scope = stream_with_hash(&db, fixture.hash_kind()).await;
                    let token = token(&scope);
                    let authority = prepared_authority(&scope, &token);
                    let empty = fixture.tree(&[]);
                    let root = fixture.commit(&empty, None);
                    let (tree, _) = fixture.capture(br#"{"schema_version":2}"#);
                    let introduced = fixture.commit(&tree, Some(&root));
                    let old = if existing { &introduced } else { &root };
                    let accepted = history_prepared(
                        &fixture,
                        &db,
                        &store,
                        history_proposal(&scope, old, ExpectedOldTip::Absent, "history-base"),
                        None,
                    )
                    .await
                    .unwrap();
                    assert!(
                        !service
                            .publish_prepared(&db, &accepted, &authority)
                            .await
                            .unwrap()
                            .idempotent
                    );
                    let before = history_snapshot(&db).await;
                    let changed_tree = if deletion {
                        empty
                    } else {
                        fixture.capture(br#"{"schema_version":2,"changed":true}"#).0
                    };
                    let changed = fixture.commit(&changed_tree, Some(&introduced));
                    let restored = fixture.commit(&tree, Some(&changed));
                    let result = history_prepared(
                        &fixture,
                        &db,
                        &store,
                        history_proposal(
                            &scope,
                            &restored,
                            ExpectedOldTip::At(old.clone()),
                            "history-reject",
                        ),
                        None,
                    )
                    .await;
                    assert!(matches!(
                        result,
                        Err(MegaError::Traces(
                            crate::common::errors::TracesError::ObjectIntegrity
                        ))
                    ));
                    assert_eq!(history_snapshot(&db).await, before);
                    assert!(
                        trace_object_storage::get_raw(
                            &store,
                            &scope.stream_id,
                            fixture.hash_kind(),
                            &changed
                        )
                        .await
                        .unwrap()
                        .is_none()
                    );
                    assert!(
                        trace_object_storage::get_raw(
                            &store,
                            &scope.stream_id,
                            fixture.hash_kind(),
                            &restored
                        )
                        .await
                        .unwrap()
                        .is_none()
                    );
                }
            }
        }
    }

    #[tokio::test]
    async fn checkpoint_history_publication_explicit_retry_and_new_key_noop_both_hashes() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_directory, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let mut fixture = Fixture::new(kind);
            let scope = stream_with_hash(&db, fixture.hash_kind()).await;
            let token = token(&scope);
            let authority = prepared_authority(&scope, &token);
            let empty = fixture.tree(&[]);
            let first = fixture.commit(&empty, None);
            let (tree, original_leaf) = fixture.capture(br#"{"schema_version":2}"#);
            let second = fixture.commit(&tree, Some(&first));
            let tip = fixture.commit(&tree, Some(&second));
            let initial = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(&scope, &tip, ExpectedOldTip::Absent, "history-initial"),
                None,
            )
            .await
            .unwrap();
            assert_eq!(initial.update().commits.len(), 3);
            let accepted = service
                .publish_prepared(&db, &initial, &authority)
                .await
                .unwrap();
            assert_eq!(accepted.new_tip, tip);
            assert!(!accepted.idempotent);
            let before = history_snapshot(&db).await;
            // Retrying the original request still validates its full history,
            // even when only the tip is resent and all parents are published.
            let retry = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(&scope, &tip, ExpectedOldTip::Absent, "history-initial"),
                Some(std::slice::from_ref(&tip)),
            )
            .await
            .unwrap();
            assert_eq!(retry.update().commits.len(), 3);
            let repeated = service
                .publish_prepared(&db, &retry, &authority)
                .await
                .unwrap();
            assert!(repeated.idempotent);
            assert_eq!(repeated.ref_sequence, accepted.ref_sequence);
            assert_eq!(history_snapshot(&db).await, before);
            let noop = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(
                    &scope,
                    &tip,
                    ExpectedOldTip::At(tip.clone()),
                    "history-noop-new-key",
                ),
                Some(std::slice::from_ref(&tip)),
            )
            .await
            .unwrap();
            assert!(noop.update().commits.is_empty());
            assert!(matches!(
                service.publish_prepared(&db, &noop, &authority).await,
                Err(MegaError::Traces(
                    crate::common::errors::TracesError::InvalidParameter
                ))
            ));
            assert_eq!(history_snapshot(&db).await, before);
            let original = crate::callisto::trace_checkpoint::Entity::find()
                .filter(crate::callisto::trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
                .filter(crate::callisto::trace_checkpoint::Column::CheckpointKey.eq("abcd"))
                .one(&db)
                .await
                .unwrap()
                .unwrap();
            assert_eq!(original.original_tree, original_leaf);
            let (_, new_leaf) = fixture.capture(br#"{"schema_version":2,"incremental":true}"#);
            let prefix = fixture.tree(&[
                ("40000", b"cd", &original_leaf),
                ("40000", b"ef", &new_leaf),
            ]);
            let checkpoints = fixture.tree(&[("40000", b"ab", &prefix)]);
            let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
            let increment = fixture.commit(&root, Some(&tip));
            let next = fixture.commit(&root, Some(&increment));
            let incremental = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(
                    &scope,
                    &next,
                    ExpectedOldTip::At(tip),
                    "history-existing-plus-multi",
                ),
                None,
            )
            .await
            .unwrap();
            assert_eq!(
                incremental
                    .update()
                    .commits
                    .iter()
                    .map(|commit| commit.oid.as_str())
                    .collect::<Vec<_>>(),
                [increment.as_str(), next.as_str()]
            );
            let published = service
                .publish_prepared(&db, &incremental, &authority)
                .await
                .unwrap();
            assert!(!published.idempotent);
            assert_eq!(published.new_tip, next);
            assert!(published.ref_sequence > accepted.ref_sequence);
            let rows = crate::callisto::trace_checkpoint::Entity::find()
                .filter(crate::callisto::trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
                .all(&db)
                .await
                .unwrap();
            assert_eq!(rows.len(), 2);
            let retained = rows
                .iter()
                .find(|row| row.checkpoint_key == "abcd")
                .unwrap();
            assert_eq!(retained.id, original.id);
            assert_eq!(retained.original_tree, original.original_tree);
            let added = rows
                .iter()
                .find(|row| row.checkpoint_key == "abef")
                .unwrap();
            assert_ne!(added.id, original.id);
            assert_eq!(added.original_tree, new_leaf);
            assert_eq!(
                trace_stream::Entity::find_by_id(&scope.stream_id)
                    .one(&db)
                    .await
                    .unwrap()
                    .unwrap()
                    .tip_oid
                    .as_deref(),
                Some(next.as_str())
            );
            assert_eq!(
                crate::callisto::trace_ref_update::Entity::find()
                    .filter(
                        crate::callisto::trace_ref_update::Column::StreamId.eq(&scope.stream_id)
                    )
                    .count(&db)
                    .await
                    .unwrap(),
                2
            );
        }
    }

    #[tokio::test]
    async fn checkpoint_history_publication_storage_defense_second_page_is_atomic() {
        use git_internal::hash::HashKind;
        use sea_orm::{QueryOrder, QuerySelect};

        use crate::{
            callisto::trace_checkpoint,
            ceres::traces::publication::tests::{Fixture, local_store},
        };

        let (_directory, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        let mut next_id = 1_u64;
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            for mismatch in [None, Some("missing"), Some("changed")] {
                let mut fixture = Fixture::new(kind);
                let scope = stream_with_hash(&db, fixture.hash_kind()).await;
                let token = token(&scope);
                let authority = prepared_authority(&scope, &token);
                let (_, leaf) = fixture.capture(br#"{"schema_version":2}"#);
                let (_, other_leaf) = fixture.capture(br#"{"schema_version":2,"unrelated":true}"#);
                assert_ne!(leaf, other_leaf);
                let names: Vec<_> = (0..129).map(|n| format!("{n:08x}")).collect();
                let entries: Vec<_> = names
                    .iter()
                    .map(|name| ("40000", name.as_bytes(), leaf.as_str()))
                    .collect();
                let prefix = fixture.tree(&entries);
                let checkpoints = fixture.tree(&[("40000", b"ab", &prefix)]);
                let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
                let tip = fixture.commit(&root, None);
                let prepared = history_prepared(
                    &fixture,
                    &db,
                    &store,
                    history_proposal(&scope, &tip, ExpectedOldTip::Absent, "second-page"),
                    None,
                )
                .await
                .unwrap();
                assert_eq!(
                    prepared
                        .final_checkpoints()
                        .unwrap()
                        .iter()
                        .unwrap()
                        .count(),
                    129
                );
                let mut ids = Vec::new();
                let mut rows = Vec::new();
                for (index, name) in names.iter().enumerate() {
                    let id = format!("00000000-0000-4000-8000-{next_id:012x}");
                    next_id += 1;
                    assert_eq!(Uuid::parse_str(&id).unwrap().to_string(), id);
                    ids.push(id.clone());
                    rows.push(trace_checkpoint::ActiveModel {
                        id: Set(id),
                        stream_id: Set(scope.stream_id.clone()),
                        checkpoint_key: Set(if index == 128 && mismatch == Some("missing") {
                            "ffffffffffff".to_owned()
                        } else {
                            format!("ab{name}")
                        }),
                        original_tree: Set(if index == 128 && mismatch == Some("changed") {
                            other_leaf.clone()
                        } else {
                            leaf.clone()
                        }),
                        created_at: Set(chrono::Utc::now().fixed_offset()),
                    });
                }
                trace_checkpoint::Entity::insert_many(rows)
                    .exec(&db)
                    .await
                    .unwrap();
                let first_page = trace_checkpoint::Entity::find()
                    .filter(trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
                    .order_by_asc(trace_checkpoint::Column::Id)
                    .limit(128)
                    .all(&db)
                    .await
                    .unwrap();
                assert_eq!(first_page.len(), 128);
                assert!(!first_page.iter().any(|row| row.id == ids[128]));
                for row in &first_page {
                    let binding = prepared
                        .final_checkpoints()
                        .unwrap()
                        .get(&row.checkpoint_key)
                        .unwrap()
                        .unwrap();
                    assert_eq!(binding.original_tree, row.original_tree);
                }
                let second_page = trace_checkpoint::Entity::find()
                    .filter(trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
                    .filter(trace_checkpoint::Column::Id.gt(first_page.last().unwrap().id.clone()))
                    .order_by_asc(trace_checkpoint::Column::Id)
                    .limit(128)
                    .all(&db)
                    .await
                    .unwrap();
                assert_eq!(second_page.len(), 1);
                assert_eq!(second_page[0].id, ids[128]);
                let last_binding = prepared
                    .final_checkpoints()
                    .unwrap()
                    .get(&second_page[0].checkpoint_key)
                    .unwrap();
                match mismatch {
                    Some("missing") => assert!(last_binding.is_none()),
                    Some("changed") => assert_ne!(
                        last_binding.unwrap().original_tree,
                        second_page[0].original_tree
                    ),
                    None => assert_eq!(
                        last_binding.unwrap().original_tree,
                        second_page[0].original_tree
                    ),
                    _ => unreachable!(),
                }
                let before = history_snapshot(&db).await;
                let result = service.publish_prepared(&db, &prepared, &authority).await;
                if mismatch.is_some() {
                    assert!(matches!(
                        result,
                        Err(MegaError::Traces(
                            crate::common::errors::TracesError::InvalidParameter
                        ))
                    ));
                    assert_eq!(history_snapshot(&db).await, before);
                } else {
                    let published = result.unwrap();
                    assert!(!published.idempotent);
                    assert_eq!(published.new_tip, tip);
                    assert_eq!(
                        trace_stream::Entity::find_by_id(&scope.stream_id)
                            .one(&db)
                            .await
                            .unwrap()
                            .unwrap()
                            .tip_oid
                            .as_deref(),
                        Some(tip.as_str())
                    );
                    assert_eq!(
                        trace_checkpoint::Entity::find()
                            .filter(trace_checkpoint::Column::StreamId.eq(&scope.stream_id))
                            .count(&db)
                            .await
                            .unwrap(),
                        129
                    );
                    assert_eq!(
                        crate::callisto::trace_ref_update::Entity::find()
                            .filter(
                                crate::callisto::trace_ref_update::Column::StreamId
                                    .eq(&scope.stream_id)
                            )
                            .count(&db)
                            .await
                            .unwrap(),
                        1
                    );
                }
            }
        }
    }

    #[tokio::test]
    async fn checkpoint_history_publication_old_tip_race_keeps_verified_baseline() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_directory, db) = open_db().await;
        let (_backend, store) = local_store().await;
        let service = TracePublishService::new(store.clone());
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let mut fixture = Fixture::new(kind);
            let scope = stream_with_hash(&db, fixture.hash_kind()).await;
            let token = token(&scope);
            let authority = prepared_authority(&scope, &token);
            let empty = fixture.tree(&[]);
            let first = fixture.commit(&empty, None);
            let initial = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(&scope, &first, ExpectedOldTip::Absent, "race-base"),
                None,
            )
            .await
            .unwrap();
            service
                .publish_prepared(&db, &initial, &authority)
                .await
                .unwrap();
            let (left_tree, _) = fixture.capture(br#"{"schema_version":2,"writer":"left"}"#);
            let left = fixture.commit(&left_tree, Some(&first));
            let (right_tree, _) = fixture.capture(br#"{"schema_version":2,"writer":"right"}"#);
            let right = fixture.commit(&right_tree, Some(&first));
            let stale = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(
                    &scope,
                    &left,
                    ExpectedOldTip::At(first.clone()),
                    "race-left",
                ),
                None,
            )
            .await
            .unwrap();
            let winner = history_prepared(
                &fixture,
                &db,
                &store,
                history_proposal(
                    &scope,
                    &right,
                    ExpectedOldTip::At(first.clone()),
                    "race-right",
                ),
                None,
            )
            .await
            .unwrap();
            service
                .publish_prepared(&db, &winner, &authority)
                .await
                .unwrap();
            let before = history_snapshot(&db).await;
            assert_eq!(stale.update().expected_old_tip, ExpectedOldTip::At(first));
            assert!(matches!(
                service.publish_prepared(&db, &stale, &authority).await,
                Err(MegaError::Traces(
                    crate::common::errors::TracesError::InvalidParameter
                ))
            ));
            assert_eq!(history_snapshot(&db).await, before);
            assert_eq!(
                trace_stream::Entity::find_by_id(&scope.stream_id)
                    .one(&db)
                    .await
                    .unwrap()
                    .unwrap()
                    .tip_oid
                    .as_deref(),
                Some(right.as_str())
            );
        }
    }

    async fn open_db() -> (tempfile::TempDir, sea_orm::DatabaseConnection) {
        let dir = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(dir.path()).await;
        apply_migrations(&db, true).await.expect("migrations");
        (dir, db)
    }

    #[derive(Clone)]
    struct Scope {
        stream_id: String,
        principal_id: String,
        target_id: String,
        path: String,
        credential_id: String,
    }

    async fn stream(db: &sea_orm::DatabaseConnection) -> Scope {
        stream_with_hash(db, "sha1").await
    }

    async fn stream_with_hash(db: &sea_orm::DatabaseConnection, hash_kind: &str) -> Scope {
        let principal_id = Uuid::new_v4().to_string();
        let target_id = Uuid::new_v4().to_string();
        let path = format!("/team/{target_id}");
        let credential_id = format!("publish-{target_id}");
        let now = chrono::Utc::now().fixed_offset();
        trace_principal::ActiveModel {
            id: Set(principal_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("principal");
        trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(path.clone()),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("target");
        crate::callisto::trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id.clone()),
            namespace: Set("static_push_token".to_owned()),
            credential_id: Set(credential_id.clone()),
            created_at: Set(now),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("binding");
        let stream_id = trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id.clone()),
            target_id: Set(target_id.clone()),
            source_repo_id: Set("source-opaque".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set(hash_kind.to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("stream")
        .id;
        Scope {
            stream_id,
            principal_id,
            target_id,
            path,
            credential_id,
        }
    }

    fn token(scope: &Scope) -> crate::config::PushTokenConfig {
        crate::config::PushTokenConfig {
            name: scope.credential_id.clone(),
            token: "synthetic-secret".to_owned(),
            paths: Some(vec![scope.path.clone()]),
        }
    }

    fn mono(conn: &sea_orm::DatabaseConnection) -> MonoStorage {
        use crate::jupiter::storage::base_storage::StorageConnector;
        MonoStorage {
            base: crate::jupiter::storage::base_storage::BaseStorage::new(std::sync::Arc::new(
                conn.clone(),
            )),
        }
    }

    async fn seed_root(mono: &MonoStorage, directories: &[&str]) {
        use git_internal::{
            hash::ObjectHash,
            internal::object::{
                ObjectTrait,
                commit::Commit,
                tree::{Tree, TreeItem, TreeItemMode},
                types::ObjectType,
            },
        };

        use crate::{callisto::mega_refs, common::utils::MEGA_BRANCH_NAME};
        let leaf = Tree::from_bytes(&[], ObjectHash::from_type_and_data(ObjectType::Tree, &[]))
            .expect("empty leaf tree");
        let root = Tree::from_tree_items(
            directories
                .iter()
                .map(|name| TreeItem {
                    mode: TreeItemMode::Tree,
                    id: leaf.id,
                    name: (*name).into(),
                })
                .collect(),
        )
        .expect("root");
        let commit = Commit::from_tree_id(root.id, vec![], "first scope root");
        mono.save_mega_trees(vec![leaf, root.clone()], commit.id, None)
            .await
            .expect("persist trees");
        mono.save_mega_commits(vec![commit.clone()], None)
            .await
            .expect("persist commit");
        mono.save_refs(
            mega_refs::Model::new(
                "/",
                MEGA_BRANCH_NAME.to_owned(),
                commit.id.to_string(),
                root.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .expect("root ref");
    }

    struct FirstScope {
        principal_id: String,
        credential_id: String,
        stream_id: String,
        epoch_id: String,
    }

    async fn first_scope(db: &sea_orm::DatabaseConnection) -> FirstScope {
        let principal_id = Uuid::new_v4().to_string();
        let credential_id = "publish-first-scope".to_owned();
        let now = chrono::Utc::now().fixed_offset();
        trace_principal::ActiveModel {
            id: Set(principal_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("principal");
        crate::callisto::trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id.clone()),
            namespace: Set("static_push_token".to_owned()),
            credential_id: Set(credential_id.clone()),
            created_at: Set(now),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("binding");
        FirstScope {
            principal_id,
            credential_id,
            stream_id: Uuid::new_v4().to_string(),
            epoch_id: Uuid::new_v4().to_string(),
        }
    }

    async fn publish(
        service: &TracePublishService,
        db: &sea_orm::DatabaseConnection,
        scope: &Scope,
        request: &PublishBytes,
    ) -> Result<PublishedRef, MegaError> {
        use crate::ceres::traces::auth::{PublishAuthority, TracesCaller};
        let token = token(scope);
        let authority = PublishAuthority {
            caller: TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token: &token,
            },
            principal_id: &scope.principal_id,
            target_id: &scope.target_id,
            authorized_path: &scope.path,
            expected_generation: 1,
            policy: None,
        };
        service.publish(db, request, &authority).await
    }

    fn request(
        stream_id: &str,
        oid: &str,
        parents: Vec<String>,
        key: &str,
        bytes: &[u8],
    ) -> PublishBytes {
        PublishBytes {
            update: PublishRef {
                stream_id: stream_id.to_owned(),
                expected_old_tip: ExpectedOldTip::Unspecified,
                ref_names: vec![TRACES_REF.to_owned()],
                delete: false,
                new_tip: oid.to_owned(),
                commits: vec![CommitParentList {
                    oid: oid.to_owned(),
                    parents,
                }],
                checkpoints: Vec::new(),
                object_oids: vec![oid.to_owned()],
                hash_kind: "sha1".to_owned(),
                idempotency_key: key.to_owned(),
                schema_id: "manifest-v1".to_owned(),
            },
            objects: vec![ObjectBytes {
                oid: oid.to_owned(),
                bytes: bytes.to_vec(),
            }],
        }
    }

    #[tokio::test]
    async fn ref_cas_persists_bytes_before_a_rejected_update() {
        let (_dir, db) = open_db().await;
        let service = TracePublishService::mock();
        let scope = stream(&db).await;
        let stream_id = scope.stream_id.clone();
        publish(
            &service,
            &db,
            &scope,
            &request(&stream_id, OID_A, Vec::new(), "first", b"commit-a"),
        )
        .await
        .expect("first");
        let rejected = request(&stream_id, OID_B, Vec::new(), "orphan", b"commit-b\xff");
        assert!(publish(&service, &db, &scope, &rejected).await.is_err());
        let stored = trace_object_storage::get_raw(&service.store, &stream_id, "sha1", OID_B)
            .await
            .expect("read")
            .expect("durable orphan");
        assert_eq!(stored, b"commit-b\xff");
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::Oid.eq(OID_B))
                .count(&db)
                .await
                .expect("membership"),
            0
        );
        let tip = trace_stream::Entity::find_by_id(&stream_id)
            .one(&db)
            .await
            .expect("stream")
            .expect("row")
            .tip_oid;
        assert_eq!(tip.as_deref(), Some(OID_A));
    }

    #[tokio::test]
    async fn ref_cas_one_winner_publishes_visible_membership() {
        let (_dir, db) = open_db().await;
        let service = TracePublishService::mock();
        let scope = stream(&db).await;
        let stream_id = scope.stream_id.clone();
        let left_db = db.clone();
        let right_db = db.clone();
        let left_service = service.clone();
        let right_service = service.clone();
        let left_scope = scope.clone();
        let right_scope = scope.clone();
        let left = tokio::spawn(async move {
            let stream_id = left_scope.stream_id.clone();
            publish(
                &left_service,
                &left_db,
                &left_scope,
                &request(&stream_id, OID_A, Vec::new(), "cas-left", b"left"),
            )
            .await
        });
        let right = tokio::spawn(async move {
            let stream_id = right_scope.stream_id.clone();
            publish(
                &right_service,
                &right_db,
                &right_scope,
                &request(&stream_id, OID_B, Vec::new(), "cas-right", b"right"),
            )
            .await
        });
        let left = left.await.expect("left");
        let right = right.await.expect("right");
        let tip = trace_stream::Entity::find_by_id(&stream_id)
            .one(&db)
            .await
            .expect("stream")
            .expect("row")
            .tip_oid
            .expect("tip");
        match (left, right) {
            (Ok(published), Err(_)) => assert_eq!(published.new_tip, tip),
            (Err(_), Ok(published)) => assert_eq!(published.new_tip, tip),
            (Ok(_), Ok(_)) => panic!("both publications succeeded"),
            (Err(left_err), Err(right_err)) => panic!("both failed: {left_err}; {right_err}"),
        }
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&stream_id))
                .filter(trace_object::Column::Visible.eq(true))
                .count(&db)
                .await
                .expect("visible"),
            1
        );
    }

    #[tokio::test]
    async fn ref_cas_rejects_extra_ref_without_a_journal() {
        let (_dir, db) = open_db().await;
        let service = TracePublishService::mock();
        let scope = stream(&db).await;
        let stream_id = scope.stream_id.clone();
        let mut request = request(&stream_id, OID_A, Vec::new(), "extra", b"ignored");
        request.update.ref_names = vec!["refs/heads/main".to_owned()];
        assert!(publish(&service, &db, &scope, &request).await.is_err());
        assert!(
            trace_stream::Entity::find_by_id(&stream_id)
                .one(&db)
                .await
                .expect("stream")
                .expect("row")
                .tip_oid
                .is_none()
        );
    }

    #[tokio::test]
    async fn publish_reauthorize_rejects_revoked_credential_and_rebound_target() {
        use sea_orm::{ColumnTrait, IntoActiveModel, QueryFilter};

        let (_dir, db) = open_db().await;
        let service = TracePublishService::mock();
        let revoked = stream(&db).await;
        let binding = crate::callisto::trace_credential_binding::Entity::find()
            .filter(
                crate::callisto::trace_credential_binding::Column::CredentialId
                    .eq(&revoked.credential_id),
            )
            .filter(
                crate::callisto::trace_credential_binding::Column::PrincipalId
                    .eq(&revoked.principal_id),
            )
            .one(&db)
            .await
            .expect("binding query")
            .expect("binding");
        let mut binding = binding.into_active_model();
        binding.retired_at = Set(Some(chrono::Utc::now().fixed_offset()));
        binding.update(&db).await.expect("retire");
        let revoked_request = request(
            &revoked.stream_id,
            OID_A,
            Vec::new(),
            "revoked",
            b"revoked-bytes",
        );
        assert!(
            publish(&service, &db, &revoked, &revoked_request)
                .await
                .is_err()
        );
        assert!(
            trace_stream::Entity::find_by_id(&revoked.stream_id)
                .one(&db)
                .await
                .expect("stream")
                .expect("row")
                .tip_oid
                .is_none()
        );

        let rebound = stream(&db).await;
        let target = trace_target::Entity::find_by_id(&rebound.target_id)
            .one(&db)
            .await
            .expect("target query")
            .expect("target");
        let mut target = target.into_active_model();
        target.project_path = Set("/other/project".to_owned());
        target.update(&db).await.expect("rebind");
        assert!(
            publish(
                &service,
                &db,
                &rebound,
                &request(&rebound.stream_id, OID_A, Vec::new(), "rebind", b"rebind"),
            )
            .await
            .is_err()
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&rebound.stream_id))
                .count(&db)
                .await
                .expect("membership"),
            0
        );

        let uncovered = stream(&db).await;
        let narrow = crate::config::PushTokenConfig {
            name: uncovered.credential_id.clone(),
            token: "synthetic-secret".to_owned(),
            paths: Some(vec!["/elsewhere".to_owned()]),
        };
        let authority = crate::ceres::traces::auth::PublishAuthority {
            caller: crate::ceres::traces::auth::TracesCaller::StaticPushToken {
                credential_id: &narrow.name,
                token: &narrow,
            },
            principal_id: &uncovered.principal_id,
            target_id: &uncovered.target_id,
            authorized_path: &uncovered.path,
            expected_generation: 1,
            policy: None,
        };
        assert!(
            service
                .publish(
                    &db,
                    &request(
                        &uncovered.stream_id,
                        OID_A,
                        Vec::new(),
                        "uncovered",
                        b"uncovered"
                    ),
                    &authority,
                )
                .await
                .is_err()
        );
        assert!(
            trace_stream::Entity::find_by_id(&uncovered.stream_id)
                .one(&db)
                .await
                .expect("stream")
                .expect("row")
                .tip_oid
                .is_none()
        );
    }

    #[tokio::test]
    async fn quarantine_publication_rejects_a_missing_base_before_the_ref() {
        use crate::ceres::traces::ingest::{LooseObject, UnpackBudget};

        let (_dir, db) = open_db().await;
        let service = TracePublishService::mock();
        let scope = stream(&db).await;
        let blob = b"quarantine-blob";
        let blob_oid = git_internal::hash::ObjectHash::from_type_and_data_for_kind(
            git_internal::hash::HashKind::Sha1,
            git_internal::internal::object::types::ObjectType::Blob,
            blob,
        )
        .expect("blob oid")
        .to_string();
        let commit = format!("tree {blob_oid}\n\nmessage\n");
        let commit_oid = git_internal::hash::ObjectHash::from_type_and_data_for_kind(
            git_internal::hash::HashKind::Sha1,
            git_internal::internal::object::types::ObjectType::Commit,
            commit.as_bytes(),
        )
        .expect("commit oid")
        .to_string();
        let open = vec![LooseObject {
            object_type: "commit".to_owned(),
            declared_oid: commit_oid.clone(),
            payload: commit.as_bytes().to_vec(),
        }];
        let ingest_id = "33333333-3333-4333-8333-333333333333";
        let token = token(&scope);
        let authority = crate::ceres::traces::auth::PublishAuthority {
            caller: crate::ceres::traces::auth::TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token: &token,
            },
            principal_id: &scope.principal_id,
            target_id: &scope.target_id,
            authorized_path: &scope.path,
            expected_generation: 1,
            policy: None,
        };
        let absent = "cccccccccccccccccccccccccccccccccccccccc";
        assert!(
            service
                .publish_quarantine(
                    &db,
                    ingest_id,
                    UnpackBudget {
                        compressed_bytes: 1,
                        expanded_bytes: 0,
                    },
                    &[],
                    &PublishRef {
                        stream_id: scope.stream_id.clone(),
                        expected_old_tip: ExpectedOldTip::Unspecified,
                        ref_names: vec![TRACES_REF.to_owned()],
                        delete: false,
                        new_tip: absent.to_owned(),
                        commits: vec![CommitParentList {
                            oid: absent.to_owned(),
                            parents: Vec::new(),
                        }],
                        checkpoints: Vec::new(),
                        object_oids: vec![absent.to_owned()],
                        hash_kind: "sha1".to_owned(),
                        idempotency_key: "missing-bytes".to_owned(),
                        schema_id: "manifest-v1".to_owned(),
                    },
                    &authority,
                )
                .await
                .is_err(),
            "membership requires durable bytes on this stream"
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                .count(&db)
                .await
                .expect("membership before bytes"),
            0
        );
        assert!(
            service
                .publish_quarantine(
                    &db,
                    ingest_id,
                    UnpackBudget {
                        compressed_bytes: commit.len() as u64,
                        expanded_bytes: 0,
                    },
                    &open,
                    &PublishRef {
                        stream_id: scope.stream_id.clone(),
                        expected_old_tip: ExpectedOldTip::Unspecified,
                        ref_names: vec![TRACES_REF.to_owned()],
                        delete: false,
                        new_tip: commit_oid.clone(),
                        commits: vec![CommitParentList {
                            oid: commit_oid.clone(),
                            parents: Vec::new(),
                        }],
                        checkpoints: Vec::new(),
                        object_oids: vec![commit_oid.clone()],
                        hash_kind: "sha1".to_owned(),
                        idempotency_key: "open-closure".to_owned(),
                        schema_id: "manifest-v1".to_owned(),
                    },
                    &authority,
                )
                .await
                .is_err()
        );
        assert_eq!(
            trace_object_storage::get_raw(&service.store, &scope.stream_id, "sha1", &commit_oid)
                .await
                .expect("durable"),
            None
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                .count(&db)
                .await
                .expect("membership"),
            0
        );

        let closed = vec![
            LooseObject {
                object_type: "blob".to_owned(),
                declared_oid: blob_oid.clone(),
                payload: blob.to_vec(),
            },
            LooseObject {
                object_type: "commit".to_owned(),
                declared_oid: commit_oid.clone(),
                payload: commit.into_bytes(),
            },
        ];
        service
            .publish_quarantine(
                &db,
                ingest_id,
                UnpackBudget {
                    compressed_bytes: 64,
                    expanded_bytes: 0,
                },
                &closed,
                &PublishRef {
                    stream_id: scope.stream_id.clone(),
                    expected_old_tip: ExpectedOldTip::Unspecified,
                    ref_names: vec![TRACES_REF.to_owned()],
                    delete: false,
                    new_tip: commit_oid.clone(),
                    commits: vec![CommitParentList {
                        oid: commit_oid.clone(),
                        parents: Vec::new(),
                    }],
                    checkpoints: Vec::new(),
                    object_oids: vec![blob_oid.clone(), commit_oid.clone()],
                    hash_kind: "sha1".to_owned(),
                    idempotency_key: "closed-quarantine".to_owned(),
                    schema_id: "manifest-v1".to_owned(),
                },
                &authority,
            )
            .await
            .expect("closed publication");
        assert_eq!(
            trace_object_storage::get_staging(&service.store, ingest_id, "sha1", &blob_oid)
                .await
                .expect("staging"),
            Some(blob.to_vec())
        );
        assert_eq!(
            trace_object_storage::get_raw(&service.store, &scope.stream_id, "sha1", &blob_oid)
                .await
                .expect("promoted"),
            Some(blob.to_vec())
        );
        assert_eq!(
            trace_object::Entity::find()
                .filter(trace_object::Column::StreamId.eq(&scope.stream_id))
                .filter(trace_object::Column::Visible.eq(true))
                .count(&db)
                .await
                .expect("visible"),
            2
        );
    }
    #[tokio::test]
    async fn first_scope_publish_binds_target_and_rolls_back_rejections() {
        use crate::{
            ceres::traces::auth::{PublishAuthority, TracesCaller},
            jupiter::storage::trace_stream_storage::ScopeFacts,
        };
        let (_dir, db) = open_db().await;
        let mono = mono(&db);
        seed_root(&mono, &["proj", "other", "third", "third-party"]).await;
        let config = crate::config::MonoConfig::default();
        let storage_dir = tempfile::TempDir::new().expect("storage dir");
        let storage_config = crate::orbit_api::factory::ObjectStorageConfig {
            storage_type: crate::orbit_api::factory::ObjectStorageBackend::Local,
            local: crate::orbit_api::factory::LocalConfig {
                root_dir: storage_dir.path().to_string_lossy().to_string(),
            },
            ..Default::default()
        };
        let store = crate::orbit::factory::ObjectStorageFactory::build(&storage_config)
            .await
            .expect("local object storage");
        let scope = first_scope(&db).await;
        let token = crate::config::PushTokenConfig {
            name: scope.credential_id.clone(),
            token: "synthetic-secret".to_owned(),
            paths: Some(vec![
                "/proj".to_owned(),
                "/other".to_owned(),
                "/third".to_owned(),
                "/third-party".to_owned(),
            ]),
        };
        let authority = PublishAuthority {
            caller: TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token: &token,
            },
            principal_id: &scope.principal_id,
            target_id: "",
            authorized_path: "/proj",
            expected_generation: 1,
            policy: None,
        };
        let facts = ScopeFacts {
            stream_id: &scope.stream_id,
            principal_id: &scope.principal_id,
            target_id: "",
            source_repo_id: "source-opaque",
            epoch_id: &scope.epoch_id,
            hash_kind: "sha1",
        };
        let service = TracePublishService::new(store);
        let first_request = request(&scope.stream_id, OID_A, Vec::new(), "first", b"a");
        let published = service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/proj",
                    facts: &facts,
                    request: &first_request,
                    authority: &authority,
                },
            )
            .await
            .expect("first scope publish");
        assert_eq!(published.stream_id, scope.stream_id);
        let target_count = trace_target::Entity::find()
            .filter(trace_target::Column::ProjectPath.eq("/proj"))
            .filter(trace_target::Column::Active.eq(true))
            .count(&db)
            .await
            .expect("target count");
        assert_eq!(target_count, 1);
        let stream_count = trace_stream::Entity::find()
            .filter(trace_stream::Column::Id.eq(&scope.stream_id))
            .count(&db)
            .await
            .expect("stream count");
        assert_eq!(stream_count, 1);

        // The same shape of first request succeeds with the authorized
        // generation on another path.
        let third_stream_id = Uuid::new_v4().to_string();
        let third_epoch_id = Uuid::new_v4().to_string();
        let third_facts = ScopeFacts {
            stream_id: &third_stream_id,
            epoch_id: &third_epoch_id,
            ..facts
        };
        let third_request = request(&third_stream_id, OID_B, Vec::new(), "third", b"b");
        let third_authority = PublishAuthority {
            authorized_path: "/third",
            ..authority
        };
        service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/third",
                    facts: &third_facts,
                    request: &third_request,
                    authority: &third_authority,
                },
            )
            .await
            .expect("authorized generation succeeds");

        // A failure after the target binding still rolls the whole transaction
        // back: the only difference from the successful request is the stale
        // generation, so the recheck is the reason it fails.
        let other_stream_id = Uuid::new_v4().to_string();
        let other_epoch_id = Uuid::new_v4().to_string();
        let other_facts = ScopeFacts {
            stream_id: &other_stream_id,
            epoch_id: &other_epoch_id,
            ..facts
        };
        let other_request = request(&other_stream_id, OID_B, Vec::new(), "other", b"b");
        let stale_generation = PublishAuthority {
            authorized_path: "/other",
            expected_generation: 99,
            ..authority
        };
        assert!(
            service
                .publish_first_scope(
                    &config,
                    &db,
                    &mono,
                    &FirstScopeRequest {
                        path: "/other",
                        facts: &other_facts,
                        request: &other_request,
                        authority: &stale_generation,
                    },
                )
                .await
                .is_err()
        );
        let other_targets = trace_target::Entity::find()
            .filter(trace_target::Column::ProjectPath.eq("/other"))
            .count(&db)
            .await
            .expect("other targets");
        assert_eq!(other_targets, 0);
        let other_streams = trace_stream::Entity::find()
            .filter(trace_stream::Column::Id.eq(&other_stream_id))
            .count(&db)
            .await
            .expect("other streams");
        assert_eq!(other_streams, 0);
        let raw = trace_object_storage::get_raw(&service.store, &other_stream_id, "sha1", OID_B)
            .await
            .expect("raw lookup");
        assert!(
            raw.is_some(),
            "raw bytes stay durable after a rejected publication"
        );
        let membership = trace_object::Entity::find()
            .filter(trace_object::Column::StreamId.eq(&other_stream_id))
            .count(&db)
            .await
            .expect("membership");
        assert_eq!(membership, 0, "rejected publication writes no membership");

        // An authorization that named a target cannot silently apply to a new
        // binding at the same path.
        let replacement = trace_target::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            target_kind: Set("native".to_owned()),
            project_path: Set("/other".to_owned()),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        }
        .insert(&db)
        .await
        .expect("replacement target");
        let proj_target = trace_target::Entity::find()
            .filter(trace_target::Column::ProjectPath.eq("/proj"))
            .filter(trace_target::Column::Active.eq(true))
            .one(&db)
            .await
            .expect("proj target lookup")
            .expect("proj target");
        let named_target = PublishAuthority {
            target_id: &proj_target.id,
            authorized_path: "/other",
            ..authority
        };
        let error = service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/other",
                    facts: &other_facts,
                    request: &other_request,
                    authority: &named_target,
                },
            )
            .await
            .expect_err("a stale authorized target id must not adopt the replacement");
        assert!(
            matches!(
                error,
                crate::common::errors::MegaError::Traces(
                    crate::common::errors::TracesError::UnknownScope
                )
            ),
            "identity rejection keeps the typed traces contract: {error:?}"
        );
        assert_eq!(
            trace_target::Entity::find()
                .filter(trace_target::Column::Id.eq(&replacement.id))
                .count(&db)
                .await
                .expect("replacement lookup"),
            1
        );

        // A preflight rejection never opens a transaction or binds a target.
        let mut bad = request(&other_stream_id, OID_B, vec![OID_A.to_owned()], "bad", b"b");
        bad.update.ref_names = vec!["refs/heads/main".to_owned()];
        assert!(
            service
                .publish_first_scope(
                    &config,
                    &db,
                    &mono,
                    &FirstScopeRequest {
                        path: "/other",
                        facts: &other_facts,
                        request: &bad,
                        authority: &authority,
                    },
                )
                .await
                .is_err()
        );

        // A missing directory never binds a target and keeps the typed contract.
        let missing = PublishAuthority {
            authorized_path: "/missing",
            ..authority
        };
        let error = service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/missing",
                    facts: &facts,
                    request: &first_request,
                    authority: &missing,
                },
            )
            .await
            .expect_err("missing directory is rejected");
        assert!(matches!(
            error,
            crate::common::errors::MegaError::Traces(
                crate::common::errors::TracesError::UnknownScope
            )
        ));

        // A non-canonical authorized path is rejected with the same typed error.
        let non_canonical = PublishAuthority {
            authorized_path: "proj",
            ..authority
        };
        let error = service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/proj",
                    facts: &facts,
                    request: &first_request,
                    authority: &non_canonical,
                },
            )
            .await
            .expect_err("non-canonical authorization is rejected");
        assert!(matches!(
            error,
            crate::common::errors::MegaError::Traces(
                crate::common::errors::TracesError::UnknownScope
            )
        ));

        // An ImportRepo namespace path never binds a native target, even when
        // the directory exists and no target row is present yet.
        let import_path = PublishAuthority {
            authorized_path: "/third-party",
            ..authority
        };
        let import_facts = ScopeFacts {
            stream_id: &other_stream_id,
            ..other_facts
        };
        let import_request = request(&other_stream_id, OID_B, Vec::new(), "import", b"b");
        let error = service
            .publish_first_scope(
                &config,
                &db,
                &mono,
                &FirstScopeRequest {
                    path: "/third-party",
                    facts: &import_facts,
                    request: &import_request,
                    authority: &import_path,
                },
            )
            .await
            .expect_err("import namespace is not native");
        assert!(matches!(
            error,
            crate::common::errors::MegaError::Traces(
                crate::common::errors::TracesError::UnknownScope
            )
        ));
        assert_eq!(
            trace_target::Entity::find()
                .filter(trace_target::Column::ProjectPath.eq("/third-party"))
                .count(&db)
                .await
                .expect("import namespace targets"),
            0
        );
        let missing_targets = trace_target::Entity::find()
            .filter(trace_target::Column::ProjectPath.eq("/missing"))
            .count(&db)
            .await
            .expect("missing targets");
        assert_eq!(missing_targets, 0);
    }
}
