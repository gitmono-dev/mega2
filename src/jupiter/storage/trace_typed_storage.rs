//! Typed git-object rows. Production publish does not call this module.
//! Commit and tree rows store the payload bytes. Blob rows store a witness;
//! the body stays in object storage.
//! The in-flight counter adds commit and tree payload bytes on the admission
//! singleton. It does not insert a typed row and it does not call object storage.
//! The import page gate compares operator limits with the database volume
//! sample, archive delay, WAL growth since the first check, and the bounded
//! orphan count. It does not read the admission singleton or the application
//! host disk.

use std::{
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Instant,
};

use futures::StreamExt;
use sea_orm::{
    ActiveModelTrait, ConnectionTrait, DatabaseConnection, DbBackend, DbErr, EntityTrait, Set,
    Statement, TransactionTrait,
};

use crate::{
    callisto::trace_git_object::{self, Model},
    common::errors::{MegaError, TracesError},
    config::TracesProtocolLimits,
    jupiter::storage::{
        object_storage::MegaObjectStorageWrapper,
        trace_object_storage::{self, get_raw},
        trace_typed_admission_storage::{ADMISSION_PUBLISH_TABLE, ADMISSION_TABLE},
        trace_typed_reservation_storage::RESERVATION_TABLE,
    },
};

/// True when PostgreSQL rejected the statement with the typed-object immutable trigger.
pub fn is_immutable_rejection(err: &DbErr) -> bool {
    err.to_string().contains("trace_git_object is immutable")
}

/// One whole-object write. `raw` is the Git payload and does not include the
/// `type size\0` header. The header is used only to recompute the object id.
pub struct TypedObjectWrite<'a> {
    pub stream_id: &'a str,
    pub hash_kind: &'a str,
    pub object_type: &'a str,
    pub raw: &'a [u8],
}

/// Insert the typed row, or return the existing row when the same identity
/// already stores the same bytes. A different payload for that identity leaves
/// the stored row unchanged. Blob bodies are written to the final object key
/// and the database row keeps `raw_bytes` NULL.
pub async fn write_typed_object<C>(
    db: &C,
    objects: Option<&MegaObjectStorageWrapper>,
    write: TypedObjectWrite<'_>,
    deadline: Instant,
) -> Result<Model, MegaError>
where
    C: ConnectionTrait,
{
    check_deadline(deadline)?;
    if !matches!(write.object_type, "commit" | "tree" | "blob") {
        return Err(MegaError::Traces(TracesError::InvalidParameter));
    }
    let oid = trace_object_storage::git_object_oid(write.hash_kind, write.object_type, write.raw)?;
    let size_bytes = i64::try_from(write.raw.len())
        .map_err(|_| MegaError::Traces(TracesError::InvalidParameter))?;
    let stored_raw = if write.object_type == "blob" {
        None
    } else {
        Some(write.raw.to_vec())
    };
    check_deadline(deadline)?;
    if let Some(existing) = read_git_object(db, write.stream_id, write.hash_kind, &oid).await? {
        return recheck_existing(objects, &write, &oid, size_bytes, existing, deadline).await;
    }
    if write.object_type == "blob" {
        let objects = objects.ok_or(MegaError::Traces(TracesError::InvalidParameter))?;
        check_deadline(deadline)?;
        trace_object_storage::put_raw(objects, write.stream_id, write.hash_kind, &oid, write.raw)
            .await?;
        check_deadline(deadline)?;
        witness_final_key(objects, write.stream_id, write.hash_kind, &oid, write.raw).await?;
    }
    check_deadline(deadline)?;
    match insert_git_object(
        db,
        write.stream_id,
        write.hash_kind,
        &oid,
        write.object_type,
        size_bytes,
        stored_raw,
    )
    .await
    {
        Ok(row) => Ok(row),
        Err(error) if is_identity_conflict(&error) => {
            check_deadline(deadline)?;
            let existing = read_git_object(db, write.stream_id, write.hash_kind, &oid)
                .await?
                .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
            recheck_existing(objects, &write, &oid, size_bytes, existing, deadline).await
        }
        Err(error) => Err(MegaError::Db(error)),
    }
}

async fn recheck_existing(
    objects: Option<&MegaObjectStorageWrapper>,
    write: &TypedObjectWrite<'_>,
    oid: &str,
    size_bytes: i64,
    existing: Model,
    deadline: Instant,
) -> Result<Model, MegaError> {
    check_deadline(deadline)?;
    let same = existing.object_type == write.object_type
        && existing.size_bytes == size_bytes
        && existing.oid == oid
        && match write.object_type {
            "blob" => existing.raw_bytes.is_none(),
            _ => existing.raw_bytes.as_deref() == Some(write.raw),
        };
    if !same {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    if write.object_type == "blob" {
        let objects = objects.ok_or(MegaError::Traces(TracesError::InvalidParameter))?;
        check_deadline(deadline)?;
        witness_final_key(objects, write.stream_id, write.hash_kind, oid, write.raw).await?;
    }
    Ok(existing)
}

async fn witness_final_key(
    objects: &MegaObjectStorageWrapper,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
    raw: &[u8],
) -> Result<(), MegaError> {
    let key = trace_object_storage::object_key(stream_id, hash_kind, oid)?;
    if !key.key.contains("/objects/") || key.key.contains("/staging/") {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    let (mut body, meta) = match objects.inner.get_stream(&key).await {
        Ok(value) => value,
        Err(error) => {
            return Err(match MegaError::from(error) {
                MegaError::ObjStorageNotFound(_) => MegaError::Traces(TracesError::ObjectIntegrity),
                _ => MegaError::Traces(TracesError::QueryTimeout),
            });
        }
    };
    if meta.size != raw.len() as i64
        || meta.content_type.as_deref() != Some("application/octet-stream")
    {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    let mut stored = Vec::new();
    while let Some(chunk) = body.next().await {
        stored.extend_from_slice(&chunk.map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?);
    }
    if stored.as_slice() != raw {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    let round_trip = get_raw(objects, stream_id, hash_kind, oid)
        .await?
        .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
    if round_trip.as_slice() != raw {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    Ok(())
}

fn check_deadline(deadline: Instant) -> Result<(), MegaError> {
    if Instant::now() >= deadline {
        Err(MegaError::Traces(TracesError::QueryTimeout))
    } else {
        Ok(())
    }
}

/// Objects in one ordinary typed write batch.
pub const TYPED_WRITE_BATCH_MAX_OBJECTS: usize = 128;
/// Raw payload bytes in one ordinary typed write batch.
pub const TYPED_WRITE_BATCH_MAX_BYTES: u64 = 16 * 1024 * 1024;
/// Write permits for one process. Publish and import share this pool.
pub const TYPED_WRITE_PERMITS_PER_INSTANCE: usize = 4;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TypedBatchObject {
    pub raw_bytes: u64,
}

/// Read batches use the same object and byte limits as write batches.
pub fn split_typed_read_batches(
    objects: &[TypedBatchObject],
) -> Result<Vec<std::ops::Range<usize>>, MegaError> {
    split_typed_write_batches(objects)
}

/// Split a publish or import page into batches. A payload larger than 16MiB
/// and within `TracesProtocolLimits::MAX_OBJECT_BYTES` is its own batch.
pub fn split_typed_write_batches(
    objects: &[TypedBatchObject],
) -> Result<Vec<std::ops::Range<usize>>, MegaError> {
    let mut batches = Vec::new();
    let mut start = 0;
    let mut count = 0usize;
    let mut bytes = 0u64;
    for (index, object) in objects.iter().enumerate() {
        if object.raw_bytes > crate::config::TracesProtocolLimits::MAX_OBJECT_BYTES {
            return Err(MegaError::Traces(TracesError::InvalidParameter));
        }
        if object.raw_bytes > TYPED_WRITE_BATCH_MAX_BYTES {
            if count > 0 {
                batches.push(start..index);
                count = 0;
                bytes = 0;
            }
            batches.push(index..index + 1);
            start = index + 1;
            continue;
        }
        let full = count == TYPED_WRITE_BATCH_MAX_OBJECTS
            || (count > 0 && bytes + object.raw_bytes > TYPED_WRITE_BATCH_MAX_BYTES);
        if full {
            batches.push(start..index);
            start = index;
            count = 0;
            bytes = 0;
        }
        count += 1;
        bytes += object.raw_bytes;
    }
    if count > 0 {
        batches.push(start..objects.len());
    }
    Ok(batches)
}

/// One process-wide pool of four write permits.
pub fn instance_write_permits() -> &'static TypedWritePermits {
    static PERMITS: std::sync::OnceLock<TypedWritePermits> = std::sync::OnceLock::new();
    PERMITS.get_or_init(|| TypedWritePermits::new(TYPED_WRITE_PERMITS_PER_INSTANCE))
}

pub struct TypedWritePermits {
    slots: Arc<tokio::sync::Semaphore>,
    held: Arc<AtomicUsize>,
    capacity: usize,
}

pub struct TypedPublishPermit {
    slot: Option<tokio::sync::OwnedSemaphorePermit>,
    held: Arc<AtomicUsize>,
}

pub struct TypedImportPermit {
    slot: Option<tokio::sync::OwnedSemaphorePermit>,
    held: Arc<AtomicUsize>,
}

impl TypedWritePermits {
    pub fn new(capacity: usize) -> Self {
        Self {
            slots: Arc::new(tokio::sync::Semaphore::new(capacity)),
            held: Arc::new(AtomicUsize::new(0)),
            capacity,
        }
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    pub fn held(&self) -> usize {
        self.held.load(Ordering::SeqCst)
    }

    /// Publish keeps this permit until [`TypedPublishPermit::release`].
    /// Returning from prewrite does not release it.
    pub async fn acquire_publish(
        &self,
        deadline: Instant,
    ) -> Result<TypedPublishPermit, MegaError> {
        let slot = self.acquire_slot(deadline).await?;
        Ok(TypedPublishPermit {
            slot: Some(slot),
            held: Arc::clone(&self.held),
        })
    }

    /// Import takes one permit for a page and releases it when `page` finishes,
    /// returns an error, or is cancelled.
    pub async fn with_import_permit<T, F, Fut>(
        &self,
        deadline: Instant,
        page: F,
    ) -> Result<T, MegaError>
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = Result<T, MegaError>>,
    {
        let permit = TypedImportPermit {
            slot: Some(self.acquire_slot(deadline).await?),
            held: Arc::clone(&self.held),
        };
        let result = page().await;
        drop(permit);
        result
    }

    async fn acquire_slot(
        &self,
        deadline: Instant,
    ) -> Result<tokio::sync::OwnedSemaphorePermit, MegaError> {
        let wait = deadline.saturating_duration_since(Instant::now());
        let slot = tokio::time::timeout(wait, Arc::clone(&self.slots).acquire_owned())
            .await
            .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
            .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
        self.held.fetch_add(1, Ordering::SeqCst);
        Ok(slot)
    }
}

impl TypedPublishPermit {
    pub fn release(mut self) {
        self.slot.take();
        self.held.fetch_sub(1, Ordering::SeqCst);
    }
}

impl Drop for TypedPublishPermit {
    fn drop(&mut self) {
        // An unreleased publish permit keeps its slot until `release`.
        if let Some(slot) = self.slot.take() {
            std::mem::forget(slot);
        }
    }
}

impl Drop for TypedImportPermit {
    fn drop(&mut self) {
        if self.slot.take().is_some() {
            self.held.fetch_sub(1, Ordering::SeqCst);
        }
    }
}

/// Read permits for one process. This pool is separate from the write pool.
pub const TYPED_READ_PERMITS_PER_INSTANCE: usize = 4;

/// One process-wide pool of four read permits.
pub fn instance_read_permits() -> &'static TypedReadPermits {
    static PERMITS: std::sync::OnceLock<TypedReadPermits> = std::sync::OnceLock::new();
    PERMITS.get_or_init(|| TypedReadPermits::new(TYPED_READ_PERMITS_PER_INSTANCE))
}

pub struct TypedReadPermits {
    slots: Arc<tokio::sync::Semaphore>,
    held: Arc<AtomicUsize>,
    capacity: usize,
}

pub struct TypedReadPermit {
    slot: Option<tokio::sync::OwnedSemaphorePermit>,
    held: Arc<AtomicUsize>,
}

impl TypedReadPermits {
    pub fn new(capacity: usize) -> Self {
        Self {
            slots: Arc::new(tokio::sync::Semaphore::new(capacity)),
            held: Arc::new(AtomicUsize::new(0)),
            capacity,
        }
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    pub fn held(&self) -> usize {
        self.held.load(Ordering::SeqCst)
    }

    /// One read batch takes one permit. Drop releases it.
    pub async fn acquire_read(&self, deadline: Instant) -> Result<TypedReadPermit, MegaError> {
        let slot = acquire_counted_slot(&self.slots, &self.held, deadline).await?;
        Ok(TypedReadPermit {
            slot: Some(slot),
            held: Arc::clone(&self.held),
        })
    }

    /// Releases the permit when `page` finishes, returns an error, or is cancelled.
    pub async fn with_read_permit<T, F, Fut>(
        &self,
        deadline: Instant,
        page: F,
    ) -> Result<T, MegaError>
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = Result<T, MegaError>>,
    {
        let permit = self.acquire_read(deadline).await?;
        let result = page().await;
        drop(permit);
        result
    }
}

impl Drop for TypedReadPermit {
    fn drop(&mut self) {
        if self.slot.take().is_some() {
            self.held.fetch_sub(1, Ordering::SeqCst);
        }
    }
}

/// SQLSTATE raised by `trace_typed_activation_fence` for isolation and state rejection.
pub const TYPED_ACTIVATION_FENCE_SQLSTATE: &str = "MX501";
/// Transaction-local setting read by `trace_typed_activation_fence`.
pub const TYPED_V2_MARK_SETTING: &str = "mega2.typed_write";
/// Value that lets an active transaction pass the activation fence.
pub const TYPED_V2_MARK_VALUE: &str = "typed-v2";

/// Mark the current transaction as a typed-v2 writer. The setting is local to
/// this transaction, so returning without a commit drops the mark.
pub async fn mark_typed_v2_transaction<C>(conn: &C) -> Result<(), MegaError>
where
    C: ConnectionTrait,
{
    conn.execute_unprepared(&format!(
        "SELECT pg_catalog.set_config('{TYPED_V2_MARK_SETTING}', '{TYPED_V2_MARK_VALUE}', true)"
    ))
    .await
    .map_err(MegaError::Db)?;
    Ok(())
}

async fn acquire_counted_slot(
    slots: &Arc<tokio::sync::Semaphore>,
    held: &AtomicUsize,
    deadline: Instant,
) -> Result<tokio::sync::OwnedSemaphorePermit, MegaError> {
    let wait = deadline.saturating_duration_since(Instant::now());
    let slot = tokio::time::timeout(wait, Arc::clone(slots).acquire_owned())
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    held.fetch_add(1, Ordering::SeqCst);
    Ok(slot)
}

fn is_identity_conflict(err: &DbErr) -> bool {
    match err {
        DbErr::Exec(sea_orm::RuntimeErr::SqlxError(error))
        | DbErr::Query(sea_orm::RuntimeErr::SqlxError(error)) => error
            .as_database_error()
            .and_then(|db| db.code().map(|code| code == "23505"))
            .unwrap_or(false),
        _ => false,
    }
}

pub async fn insert_git_object<C>(
    db: &C,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
    object_type: &str,
    size_bytes: i64,
    raw_bytes: Option<Vec<u8>>,
) -> Result<Model, DbErr>
where
    C: ConnectionTrait,
{
    trace_git_object::ActiveModel {
        stream_id: Set(stream_id.to_owned()),
        hash_kind: Set(hash_kind.to_owned()),
        oid: Set(oid.to_owned()),
        object_type: Set(object_type.to_owned()),
        size_bytes: Set(size_bytes),
        raw_bytes: Set(raw_bytes),
    }
    .insert(db)
    .await
}

pub async fn read_git_object<C>(
    db: &C,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
) -> Result<Option<Model>, DbErr>
where
    C: ConnectionTrait,
{
    trace_git_object::Entity::find_by_id((
        stream_id.to_owned(),
        hash_kind.to_owned(),
        oid.to_owned(),
    ))
    .one(db)
    .await
}

/// Why one visible member does not match its typed row.
#[derive(Debug)]
pub(crate) enum HistoricalVerifyError {
    Db(DbErr),
    MissingTypedRow,
    TypeMismatch,
    CommitTreeBytes,
    BlobSize,
    BlobOid,
    BlobRawStored,
}

/// Compare one historical payload with the typed row for the same identity.
///
/// Commit and tree rows must store those exact bytes. A blob row stores no
/// payload; its witness size must equal the body length, and hashing that body
/// as a blob must reproduce the object id.
pub(crate) async fn verify_historical_member<C>(
    db: &C,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
    object_type: &str,
    historical: &[u8],
) -> Result<(), HistoricalVerifyError>
where
    C: ConnectionTrait,
{
    let Some(row) = read_git_object(db, stream_id, hash_kind, oid)
        .await
        .map_err(HistoricalVerifyError::Db)?
    else {
        return Err(HistoricalVerifyError::MissingTypedRow);
    };
    if row.object_type != object_type {
        return Err(HistoricalVerifyError::TypeMismatch);
    }
    let size = i64::try_from(historical.len()).map_err(|_| HistoricalVerifyError::BlobSize)?;
    match object_type {
        "commit" | "tree" => {
            if row.raw_bytes.as_deref() != Some(historical) || row.size_bytes != size {
                return Err(HistoricalVerifyError::CommitTreeBytes);
            }
        }
        "blob" => {
            if row.raw_bytes.is_some() {
                return Err(HistoricalVerifyError::BlobRawStored);
            }
            if row.size_bytes != size {
                return Err(HistoricalVerifyError::BlobSize);
            }
            let actual = trace_object_storage::git_object_oid(hash_kind, "blob", historical)
                .map_err(|_| HistoricalVerifyError::BlobOid)?;
            if actual != oid {
                return Err(HistoricalVerifyError::BlobOid);
            }
        }
        _ => return Err(HistoricalVerifyError::TypeMismatch),
    }
    Ok(())
}

/// Bytes reserved for one typed object that is not visible yet.
/// `counted_bytes` is the number added to the admission singleton.
/// A blob body contributes zero. A row that already exists is not added again.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InFlightReservation {
    pub reservation_id: String,
    pub counted_bytes: i64,
    pub reserved_total: i64,
    pub inserted: bool,
}

/// Add this object's typed bytes to the in-flight total.
/// The only lock is `SELECT ... FOR UPDATE` on the admission singleton.
/// Commit and tree payload lengths are counted. Blob bodies are not.
/// An object that is already visible is not counted and gets no reservation row.
/// A failure rolls this transaction back, so no reservation row remains.
/// This function does not insert a typed row, does not call `put_raw`, and does
/// not update the import cursor.
pub async fn reserve_in_flight_typed_bytes(
    db: &DatabaseConnection,
    stream_id: &str,
    idempotency_key: &str,
    oid: &str,
    hash_kind: &str,
    object_type: &str,
    typed_bytes: i64,
) -> Result<InFlightReservation, MegaError> {
    if stream_id.is_empty()
        || idempotency_key.is_empty()
        || oid.is_empty()
        || hash_kind.is_empty()
        || !matches!(object_type, "commit" | "tree" | "blob")
        || typed_bytes < 0
    {
        return Err(MegaError::Traces(TracesError::InvalidParameter));
    }
    let counted = if object_type == "blob" {
        0
    } else {
        typed_bytes
    };
    let timeout_seconds = i64::try_from(TracesProtocolLimits::INGEST_TIMEOUT_SECONDS)
        .map_err(|_| MegaError::Traces(TracesError::InvalidParameter))?;
    let txn = db.begin().await?;
    let result = reserve_in_flight_locked(
        &txn,
        stream_id,
        idempotency_key,
        oid,
        hash_kind,
        counted,
        timeout_seconds,
    )
    .await;
    match result {
        Ok(reservation) => {
            txn.commit().await?;
            Ok(reservation)
        }
        Err(error) => {
            txn.rollback().await?;
            Err(error)
        }
    }
}

async fn reserve_in_flight_locked<C>(
    txn: &C,
    stream_id: &str,
    idempotency_key: &str,
    oid: &str,
    hash_kind: &str,
    counted: i64,
    timeout_seconds: i64,
) -> Result<InFlightReservation, MegaError>
where
    C: ConnectionTrait,
{
    let locked = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!("SELECT reserved_bytes FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"),
        ))
        .await?;
    let Some(locked) = locked else {
        return Err(MegaError::Other(
            "traces admission singleton is missing".to_owned(),
        ));
    };
    let current = locked
        .try_get::<Option<i64>>("", "reserved_bytes")?
        .unwrap_or(0);
    let visible = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT oid FROM trace_object \
             WHERE stream_id = $1 AND hash_kind = $2 AND oid = $3 AND visible \
             LIMIT 1",
            [
                sea_orm::Value::from(stream_id.to_owned()),
                sea_orm::Value::from(hash_kind.to_owned()),
                sea_orm::Value::from(oid.to_owned()),
            ],
        ))
        .await?;
    if visible.is_some() {
        return Ok(InFlightReservation {
            reservation_id: String::new(),
            counted_bytes: 0,
            reserved_total: current,
            inserted: false,
        });
    }
    let reservation_id = uuid::Uuid::new_v4().to_string();
    let inserted = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "INSERT INTO {RESERVATION_TABLE} (
                    stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
                 ) VALUES (
                    $1, $2, $3,
                    clock_timestamp() + ($4::bigint * interval '1 second'),
                    $5, $6
                 )
                 ON CONFLICT (stream_id, idempotency_key, oid) DO NOTHING
                 RETURNING reservation_id, counted_bytes"
            ),
            [
                sea_orm::Value::from(stream_id.to_owned()),
                sea_orm::Value::from(idempotency_key.to_owned()),
                sea_orm::Value::from(oid.to_owned()),
                sea_orm::Value::from(timeout_seconds),
                sea_orm::Value::from(reservation_id),
                sea_orm::Value::from(counted),
            ],
        ))
        .await?;
    let Some(inserted) = inserted else {
        let existing = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT reservation_id, counted_bytes FROM {RESERVATION_TABLE} \
                     WHERE stream_id = $1 AND idempotency_key = $2 AND oid = $3"
                ),
                [
                    sea_orm::Value::from(stream_id.to_owned()),
                    sea_orm::Value::from(idempotency_key.to_owned()),
                    sea_orm::Value::from(oid.to_owned()),
                ],
            ))
            .await?
            .ok_or_else(|| MegaError::Other("traces reservation row is missing".to_owned()))?;
        return Ok(InFlightReservation {
            reservation_id: existing.try_get("", "reservation_id")?,
            counted_bytes: existing.try_get("", "counted_bytes")?,
            reserved_total: current,
            inserted: false,
        });
    };
    let reservation_id: String = inserted.try_get("", "reservation_id")?;
    let counted_bytes: i64 = inserted.try_get("", "counted_bytes")?;
    let updated = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} \
                 SET reserved_bytes = coalesce(reserved_bytes, 0) + $1 \
                 WHERE singleton \
                 RETURNING reserved_bytes"
            ),
            [sea_orm::Value::from(counted_bytes)],
        ))
        .await?
        .ok_or_else(|| MegaError::Other("traces admission singleton is missing".to_owned()))?;
    Ok(InFlightReservation {
        reservation_id,
        counted_bytes,
        reserved_total: updated.try_get("", "reserved_bytes")?,
        inserted: true,
    })
}

/// One page of expired reservations. The next page is a later call.
pub const RESERVATION_RECONCILE_PAGE: i64 = 128;

/// Rows removed by one reconcile, and the singleton total after that page.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReservationReconcile {
    pub deleted_rows: i64,
    pub released_bytes: i64,
    pub reserved_total: i64,
}

/// One object offered to the admission gate. Blob bodies count zero.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AdmissionObject {
    pub oid: String,
    pub hash_kind: String,
    pub object_type: String,
    pub typed_bytes: i64,
}

/// Result of one publish admission: the reservation ids it inserted.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PublishAdmission {
    pub reservation_ids: Vec<String>,
    pub reserved_total: i64,
    pub publish_id: String,
}

/// Check the publish admission singleton and insert this publish's reservation
/// rows in one short transaction. The transaction locks only the singleton.
/// Timeouts are set before that lock. A refusal inserts no row.
pub async fn admit_publication(
    db: &DatabaseConnection,
    stream_id: &str,
    idempotency_key: &str,
    objects: &[AdmissionObject],
) -> Result<PublishAdmission, MegaError> {
    if stream_id.is_empty() || idempotency_key.is_empty() {
        return Err(MegaError::Traces(TracesError::InvalidParameter));
    }
    let txn = db.begin().await?;
    let result = admit_locked(&txn, stream_id, idempotency_key, objects).await;
    match result {
        Ok(admission) => {
            txn.commit().await?;
            Ok(admission)
        }
        Err(error) => {
            txn.rollback().await?;
            Err(error)
        }
    }
}

fn admission_rejected() -> MegaError {
    MegaError::Traces(TracesError::AdmissionRejected)
}

/// Pure admission predicate. `delay` is `None` when the archive view is
/// unavailable. A closed gate does not need it.
pub fn evaluate_admission(
    gate: Option<&str>,
    delay_limit: Option<i32>,
    current: i64,
    limit: Option<i64>,
    counted: i64,
    delay: Option<i64>,
) -> Result<(), MegaError> {
    let Some(limit) = limit else {
        return Err(admission_rejected());
    };
    match gate {
        Some("closed") => {}
        Some("open") => {
            let Some(delay_limit) = delay_limit else {
                return Err(admission_rejected());
            };
            let Some(delay) = delay else {
                return Err(admission_rejected());
            };
            if delay > i64::from(delay_limit) {
                return Err(admission_rejected());
            }
        }
        _ => return Err(admission_rejected()),
    }
    if current.saturating_add(counted) > limit {
        return Err(admission_rejected());
    }
    Ok(())
}

async fn permits_from_instance(locked: &sea_orm::QueryResult) -> Result<i64, MegaError> {
    let instance: Option<i32> = locked
        .try_get("", "instance_limit")
        .map_err(|_| admission_rejected())?;
    Ok(i64::from(instance.unwrap_or(0)).saturating_mul(4))
}

async fn relation_size_locked<C>(txn: &C) -> Result<i64, MegaError>
where
    C: ConnectionTrait,
{
    let row = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT (pg_total_relation_size('trace_git_object')
                   + pg_total_relation_size('trace_object')
                   + pg_total_relation_size('trace_ref_update'))::bigint AS v"
                .to_owned(),
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    row.try_get("", "v").map_err(|_| admission_rejected())
}

async fn admit_locked<C>(
    txn: &C,
    stream_id: &str,
    idempotency_key: &str,
    objects: &[AdmissionObject],
) -> Result<PublishAdmission, MegaError>
where
    C: ConnectionTrait,
{
    for statement in [
        "SET LOCAL lock_timeout = '2s'",
        "SET LOCAL statement_timeout = '2s'",
    ] {
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            statement.to_owned(),
        ))
        .await
        .map_err(|_| admission_rejected())?;
    }
    let locked = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "SELECT archive_gate, archive_delay_seconds, reserved_bytes, reserved_byte_limit, \
                        data_probe_id, wal_probe_id, probe_fresh_seconds, \
                        instance_limit, wal_coefficient, external_wal_bytes, \
                        data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes, \
                        data_sampled_at, sample_admitted_count, last_finished_at, \
                        data_unconfirmed_bytes, wal_unconfirmed_bytes, \
                        data_seen_relation_bytes, wal_seen_directory_bytes, \
                        data_fixed_bytes, data_per_object_bytes, \
                        wal_fixed_bytes, wal_per_object_bytes \
                 FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"
            ),
        ))
        .await
        .map_err(|_| admission_rejected())?;
    let Some(locked) = locked else {
        return Err(admission_rejected());
    };
    let gate: Option<String> = locked
        .try_get("", "archive_gate")
        .map_err(|_| admission_rejected())?;
    let delay_limit: Option<i32> = locked
        .try_get("", "archive_delay_seconds")
        .map_err(|_| admission_rejected())?;
    let current: i64 = locked
        .try_get::<Option<i64>>("", "reserved_bytes")
        .map_err(|_| admission_rejected())?
        .unwrap_or(0);
    let limit: Option<i64> = locked
        .try_get("", "reserved_byte_limit")
        .map_err(|_| admission_rejected())?;
    let delay = if gate.as_deref() == Some("open") {
        txn.query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            ARCHIVE_DELAY_SQL.to_owned(),
        ))
        .await
        .ok()
        .flatten()
        .and_then(|row| row.try_get::<i64>("", "v").ok())
    } else {
        None
    };
    let data_probe: Option<String> = locked
        .try_get("", "data_probe_id")
        .map_err(|_| admission_rejected())?;
    let wal_probe: Option<String> = locked
        .try_get("", "wal_probe_id")
        .map_err(|_| admission_rejected())?;
    let fresh: Option<i32> = locked
        .try_get("", "probe_fresh_seconds")
        .map_err(|_| admission_rejected())?;
    let mut counted: i64 = 0;
    for object in objects {
        if object.object_type == "blob" {
            continue;
        }
        let visible = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT oid FROM trace_object \
                 WHERE stream_id = $1 AND hash_kind = $2 AND oid = $3 AND visible LIMIT 1",
                [
                    sea_orm::Value::from(stream_id.to_owned()),
                    sea_orm::Value::from(object.hash_kind.clone()),
                    sea_orm::Value::from(object.oid.clone()),
                ],
            ))
            .await
            .map_err(|_| admission_rejected())?;
        if visible.is_none() {
            counted = counted.saturating_add(object.typed_bytes.max(0));
        }
    }
    evaluate_admission(gate.as_deref(), delay_limit, current, limit, counted, delay)?;
    let data_sample = sample_volume_locked(txn, data_probe.as_deref(), fresh).await?;
    let wal_sample = sample_volume_locked(txn, wal_probe.as_deref(), fresh).await?;
    let instance_limit: Option<i32> = locked
        .try_get("", "instance_limit")
        .map_err(|_| admission_rejected())?;
    let data_coefficient: Option<i32> = locked
        .try_get("", "data_coefficient")
        .map_err(|_| admission_rejected())?;
    let external_data_bytes: Option<i64> = locked
        .try_get("", "external_data_bytes")
        .map_err(|_| admission_rejected())?;
    let data_margin: Option<i64> = locked
        .try_get("", "data_free_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_coefficient: Option<i32> = locked
        .try_get("", "wal_coefficient")
        .map_err(|_| admission_rejected())?;
    let external_wal_bytes: Option<i64> = locked
        .try_get("", "external_wal_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_margin: Option<i64> = locked
        .try_get("", "wal_free_bytes")
        .map_err(|_| admission_rejected())?;
    let data_fixed: Option<i64> = locked
        .try_get("", "data_fixed_bytes")
        .map_err(|_| admission_rejected())?;
    let data_per_object: Option<i64> = locked
        .try_get("", "data_per_object_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_fixed: Option<i64> = locked
        .try_get("", "wal_fixed_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_per_object: Option<i64> = locked
        .try_get("", "wal_per_object_bytes")
        .map_err(|_| admission_rejected())?;
    if data_fixed.is_none()
        || data_per_object.is_none()
        || wal_fixed.is_none()
        || wal_per_object.is_none()
    {
        return Err(admission_rejected());
    }
    let mut data_unconfirmed: i64 = locked
        .try_get::<Option<i64>>("", "data_unconfirmed_bytes")
        .map_err(|_| admission_rejected())?
        .unwrap_or(0);
    let wal_unconfirmed: i64 = locked
        .try_get::<Option<i64>>("", "wal_unconfirmed_bytes")
        .map_err(|_| admission_rejected())?
        .unwrap_or(0);
    let seen: Option<i64> = locked
        .try_get("", "data_seen_relation_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_seen: Option<i64> = locked
        .try_get("", "wal_seen_directory_bytes")
        .map_err(|_| admission_rejected())?;
    if wal_seen.is_none() {
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!("UPDATE {ADMISSION_TABLE} SET wal_seen_directory_bytes = $1 WHERE singleton"),
            [sea_orm::Value::from(wal_sample.used_bytes)],
        ))
        .await
        .map_err(|_| admission_rejected())?;
    }
    let last_finished: Option<chrono::DateTime<chrono::FixedOffset>> = locked
        .try_get("", "last_finished_at")
        .map_err(|_| admission_rejected())?;
    let relation_size = relation_size_locked(txn).await?;
    let later_than_end = last_finished.is_none_or(|end| data_sample.sampled_at > end);
    if later_than_end
        && let Some(seen) = seen
        && relation_size > seen
    {
        let covered = relation_size.saturating_sub(seen);
        data_unconfirmed = if covered >= data_unconfirmed {
            0
        } else {
            data_unconfirmed - covered
        };
    }
    let new_seen = seen.map_or(relation_size, |seen| seen.max(relation_size));
    txn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "UPDATE {ADMISSION_TABLE} SET data_unconfirmed_bytes = $1, \
                    data_seen_relation_bytes = $2 WHERE singleton"
        ),
        [
            sea_orm::Value::from(data_unconfirmed),
            sea_orm::Value::from(new_seen),
        ],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    evaluate_volume_budget(
        &data_sample,
        &wal_sample,
        instance_limit,
        data_coefficient,
        external_data_bytes,
        data_margin,
        wal_coefficient,
        external_wal_bytes,
        wal_margin,
        data_unconfirmed,
        wal_unconfirmed,
    )?;
    // Sample admission count. The same sampled_at admits at most
    // instances x 4 publishes, counting finished ones.
    let limit_count = permits_from_instance(&locked).await?;
    let stored_sampled_at: Option<chrono::DateTime<chrono::FixedOffset>> = locked
        .try_get("", "data_sampled_at")
        .map_err(|_| admission_rejected())?;
    let stored_count: i64 = locked
        .try_get::<Option<i64>>("", "sample_admitted_count")
        .map_err(|_| admission_rejected())?
        .unwrap_or(0);
    let (new_count, new_closed) = if stored_sampled_at == Some(data_sample.sampled_at) {
        if stored_count >= limit_count {
            return Err(admission_rejected());
        }
        let next = stored_count + 1;
        (next, next >= limit_count)
    } else if stored_sampled_at.is_none_or(|old| data_sample.sampled_at > old) {
        // A later sample clears the count only after every earlier counted
        // publish ended and the sample is strictly later than the latest end.
        let unfinished = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "SELECT count(*)::bigint AS v FROM {ADMISSION_PUBLISH_TABLE} \
                     WHERE status = 'pending' AND counted_at IS NOT NULL AND counted_at < $1"
                ),
                [sea_orm::Value::from(data_sample.sampled_at)],
            ))
            .await
            .map_err(|_| admission_rejected())?
            .ok_or_else(admission_rejected)?
            .try_get::<i64>("", "v")
            .map_err(|_| admission_rejected())?;
        let previous_rows = match stored_sampled_at {
            Some(previous) => txn
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    format!(
                        "SELECT count(*)::bigint AS v FROM {ADMISSION_PUBLISH_TABLE} \
                         WHERE counted_at = $1"
                    ),
                    [sea_orm::Value::from(previous)],
                ))
                .await
                .map_err(|_| admission_rejected())?
                .ok_or_else(admission_rejected)?
                .try_get::<i64>("", "v")
                .map_err(|_| admission_rejected())?,
            None => 0,
        };
        let missing_rows = stored_count > 0 && previous_rows == 0;
        let after_end = last_finished.is_none_or(|end| data_sample.sampled_at > end);
        if unfinished > 0 || !after_end || missing_rows {
            if stored_count >= limit_count {
                return Err(admission_rejected());
            }
            (stored_count + 1, stored_count + 1 >= limit_count)
        } else {
            (1, 1 >= limit_count)
        }
    } else {
        return Err(admission_rejected());
    };
    txn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "UPDATE {ADMISSION_TABLE} SET data_sampled_at = $1, wal_sampled_at = $2, \
                    sample_admitted_count = $3, sample_closed = $4 WHERE singleton"
        ),
        [
            sea_orm::Value::from(data_sample.sampled_at),
            sea_orm::Value::from(wal_sample.sampled_at),
            sea_orm::Value::from(new_count),
            sea_orm::Value::from(new_closed),
        ],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    let mut reservation_ids = Vec::new();
    for object in objects {
        let visible = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT oid FROM trace_object \
                 WHERE stream_id = $1 AND hash_kind = $2 AND oid = $3 AND visible LIMIT 1",
                [
                    sea_orm::Value::from(stream_id.to_owned()),
                    sea_orm::Value::from(object.hash_kind.clone()),
                    sea_orm::Value::from(object.oid.clone()),
                ],
            ))
            .await
            .map_err(|_| admission_rejected())?;
        if visible.is_some() {
            continue;
        }
        let bytes = if object.object_type == "blob" {
            0
        } else {
            object.typed_bytes.max(0)
        };
        let reservation_id = uuid::Uuid::new_v4().to_string();
        let inserted = txn
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "INSERT INTO {RESERVATION_TABLE} (
                        stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
                     ) VALUES (
                        $1, $2, $3,
                        clock_timestamp() + ($4::bigint * interval '1 second'),
                        $5, $6
                     )
                     ON CONFLICT (stream_id, idempotency_key, oid) DO NOTHING
                     RETURNING reservation_id"
                ),
                [
                    sea_orm::Value::from(stream_id.to_owned()),
                    sea_orm::Value::from(idempotency_key.to_owned()),
                    sea_orm::Value::from(object.oid.clone()),
                    sea_orm::Value::from(3600_i64),
                    sea_orm::Value::from(reservation_id.clone()),
                    sea_orm::Value::from(bytes),
                ],
            ))
            .await
            .map_err(|_| admission_rejected())?;
        if inserted.is_some() {
            reservation_ids.push(reservation_id);
        }
    }
    let publish_id = uuid::Uuid::new_v4().to_string();
    let object_count = i64::try_from(objects.len()).unwrap_or(i64::MAX);
    txn.query_one_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "INSERT INTO {ADMISSION_PUBLISH_TABLE} (
                reservation_id, status, finished_at, counted_at, transaction_id,
                stream_id, idempotency_key, commit_tree_raw_bytes, journal_id,
                object_count, started
             ) VALUES ($1, 'pending', NULL, $6, NULL, $2, $3, $4, NULL, $5, false)
             RETURNING reservation_id"
        ),
        [
            sea_orm::Value::from(publish_id.clone()),
            sea_orm::Value::from(stream_id.to_owned()),
            sea_orm::Value::from(idempotency_key.to_owned()),
            sea_orm::Value::from(counted),
            sea_orm::Value::from(object_count),
            sea_orm::Value::from(data_sample.sampled_at),
        ],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    let updated = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} \
                 SET reserved_bytes = coalesce(reserved_bytes, 0) + $1 \
                 WHERE singleton RETURNING reserved_bytes"
            ),
            [sea_orm::Value::from(counted)],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    Ok(PublishAdmission {
        reservation_ids,
        reserved_total: updated
            .try_get("", "reserved_bytes")
            .map_err(|_| admission_rejected())?,
        publish_id,
    })
}

async fn sample_volume_locked<C>(
    txn: &C,
    probe: Option<&str>,
    fresh_seconds: Option<i32>,
) -> Result<VolumeSample, MegaError>
where
    C: ConnectionTrait,
{
    let Some(probe) = probe.filter(|value| !value.is_empty()) else {
        return Err(admission_rejected());
    };
    let Some(fresh_seconds) = fresh_seconds.filter(|value| *value > 0) else {
        return Err(admission_rejected());
    };
    let sample = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            VOLUME_SAMPLE_SQL,
            [sea_orm::Value::from(probe.to_owned())],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    let volume_id: String = sample
        .try_get("", "volume_id")
        .map_err(|_| admission_rejected())?;
    if volume_id != probe {
        return Err(admission_rejected());
    }
    let free_bytes: i64 = sample
        .try_get("", "free_bytes")
        .map_err(|_| admission_rejected())?;
    let used_bytes: i64 = sample
        .try_get("", "used_bytes")
        .map_err(|_| admission_rejected())?;
    let sampled_at: chrono::DateTime<chrono::FixedOffset> = sample
        .try_get("", "sampled_at")
        .map_err(|_| admission_rejected())?;
    let age = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT floor(extract(epoch FROM (clock_timestamp() - $1::timestamptz)))::bigint AS v",
            [sea_orm::Value::from(sampled_at)],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?
        .try_get::<i64>("", "v")
        .map_err(|_| admission_rejected())?;
    if age > i64::from(fresh_seconds) {
        return Err(admission_rejected());
    }
    Ok(VolumeSample {
        free_bytes,
        used_bytes,
        volume_id,
        sampled_at,
    })
}

/// One GiB as the existing decoded publish bound.
pub const SAMPLE_BUDGET_UNIT_BYTES: i64 = 1024 * 1024 * 1024;

/// Compare the two sampled free-byte readings with the operator budgets.
///
/// The same `volume_id` means one capacity pool: the smaller reading must cover
/// the data and WAL budgets together. Different volumes compare separately.
#[allow(clippy::too_many_arguments)]
pub fn evaluate_volume_budget(
    data: &VolumeSample,
    wal: &VolumeSample,
    instance_limit: Option<i32>,
    data_coefficient: Option<i32>,
    external_data_bytes: Option<i64>,
    data_margin: Option<i64>,
    wal_coefficient: Option<i32>,
    external_wal_bytes: Option<i64>,
    wal_margin: Option<i64>,
    data_unconfirmed: i64,
    wal_unconfirmed: i64,
) -> Result<(), MegaError> {
    let instance = instance_limit
        .filter(|value| *value >= 1)
        .ok_or_else(admission_rejected)?;
    let data_coefficient = data_coefficient
        .filter(|value| *value >= 1)
        .ok_or_else(admission_rejected)?;
    let wal_coefficient = wal_coefficient
        .filter(|value| *value >= 1)
        .ok_or_else(admission_rejected)?;
    let external_data = external_data_bytes
        .filter(|value| *value >= 0)
        .ok_or_else(admission_rejected)?;
    let external_wal = external_wal_bytes
        .filter(|value| *value >= 0)
        .ok_or_else(admission_rejected)?;
    let data_margin = data_margin
        .filter(|value| *value >= 0)
        .ok_or_else(admission_rejected)?;
    let wal_margin = wal_margin
        .filter(|value| *value >= 0)
        .ok_or_else(admission_rejected)?;
    let permits = i64::from(instance).saturating_mul(4);
    let data_budget = permits
        .saturating_mul(SAMPLE_BUDGET_UNIT_BYTES)
        .saturating_mul(i64::from(data_coefficient))
        .saturating_add(external_data)
        .saturating_add(data_margin)
        .saturating_add(data_unconfirmed.max(0));
    let wal_budget = permits
        .saturating_mul(SAMPLE_BUDGET_UNIT_BYTES)
        .saturating_mul(i64::from(wal_coefficient))
        .saturating_add(external_wal)
        .saturating_add(wal_margin)
        .saturating_add(wal_unconfirmed.max(0));
    if data.volume_id == wal.volume_id {
        let shared = data.free_bytes.min(wal.free_bytes);
        if shared < data_budget.saturating_add(wal_budget) {
            return Err(admission_rejected());
        }
    } else {
        if data.free_bytes < data_budget {
            return Err(admission_rejected());
        }
        if wal.free_bytes < wal_budget {
            return Err(admission_rejected());
        }
    }
    Ok(())
}

/// Mark this admitted publish as started before its publish transaction opens.
/// The write commits on the dedicated connection.
pub async fn mark_publish_started(
    db: &DatabaseConnection,
    publish_id: &str,
) -> Result<(), MegaError> {
    let updated = db
        .execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_PUBLISH_TABLE} SET started = true \
                 WHERE reservation_id = $1 AND status = 'pending'"
            ),
            [sea_orm::Value::from(publish_id.to_owned())],
        ))
        .await
        .map_err(|_| admission_rejected())?;
    if updated.rows_affected() != 1 {
        return Err(admission_rejected());
    }
    Ok(())
}

/// Write the journal id inside the publish transaction. It rolls back with it.
pub async fn set_publish_journal_id<C>(
    conn: &C,
    publish_id: &str,
    journal_id: &str,
) -> Result<(), MegaError>
where
    C: ConnectionTrait,
{
    conn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "UPDATE {ADMISSION_PUBLISH_TABLE} SET journal_id = $1 \
             WHERE reservation_id = $2 AND status = 'pending'"
        ),
        [
            sea_orm::Value::from(journal_id.to_owned()),
            sea_orm::Value::from(publish_id.to_owned()),
        ],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    Ok(())
}

/// How a counted publish ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PublishOutcome {
    Commit,
    Rollback,
    Cancel,
}

/// Finish one publish in a short transaction that locks the singleton.
/// A second call does not move `finished_at` or add unconfirmed bytes again.
pub async fn finish_publish(
    db: &DatabaseConnection,
    publish_id: &str,
    journal_id: Option<&str>,
    outcome: PublishOutcome,
) -> Result<(), MegaError> {
    let txn = db.begin().await?;
    txn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!("SELECT 1 FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"),
        [],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    let updated = txn
        .execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_PUBLISH_TABLE} \
                 SET status = 'finished', finished_at = clock_timestamp(), \
                     journal_id = COALESCE($2, journal_id) \
                 WHERE reservation_id = $1 AND status = 'pending'"
            ),
            [
                sea_orm::Value::from(publish_id.to_owned()),
                sea_orm::Value::from(journal_id.map(str::to_owned)),
            ],
        ))
        .await
        .map_err(|_| admission_rejected())?;
    if updated.rows_affected() > 0 {
        add_unconfirmed_locked(&txn, publish_id, outcome).await?;
        release_publish_reservations_locked(&txn, publish_id).await?;
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} SET last_finished_at = greatest(
                    coalesce(last_finished_at, to_timestamp(0)), clock_timestamp())
                 WHERE singleton"
            ),
        ))
        .await
        .map_err(|_| admission_rejected())?;
    }
    txn.commit().await?;
    Ok(())
}

async fn release_publish_reservations_locked<C>(txn: &C, publish_id: &str) -> Result<(), MegaError>
where
    C: ConnectionTrait,
{
    let publish = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "SELECT stream_id, idempotency_key FROM {ADMISSION_PUBLISH_TABLE} \
                 WHERE reservation_id = $1"
            ),
            [sea_orm::Value::from(publish_id.to_owned())],
        ))
        .await
        .map_err(|_| admission_rejected())?;
    let Some(publish) = publish else {
        return Ok(());
    };
    let stream_id: String = publish
        .try_get("", "stream_id")
        .map_err(|_| admission_rejected())?;
    let idempotency_key: String = publish
        .try_get("", "idempotency_key")
        .map_err(|_| admission_rejected())?;
    let released = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "WITH doomed AS (
                    DELETE FROM {RESERVATION_TABLE}
                    WHERE stream_id = $1 AND idempotency_key = $2
                    RETURNING counted_bytes
                 )
                 SELECT coalesce(sum(counted_bytes), 0)::bigint AS released FROM doomed"
            ),
            [
                sea_orm::Value::from(stream_id),
                sea_orm::Value::from(idempotency_key),
            ],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?
        .try_get::<i64>("", "released")
        .map_err(|_| admission_rejected())?;
    if released > 0 {
        txn.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} SET reserved_bytes = greatest(
                    coalesce(reserved_bytes, 0) - $1, 0) WHERE singleton"
            ),
            [sea_orm::Value::from(released)],
        ))
        .await
        .map_err(|_| admission_rejected())?;
    }
    Ok(())
}

async fn add_unconfirmed_locked<C>(
    txn: &C,
    publish_id: &str,
    outcome: PublishOutcome,
) -> Result<(), MegaError>
where
    C: ConnectionTrait,
{
    if outcome == PublishOutcome::Cancel {
        return Ok(());
    }
    let publish = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "SELECT commit_tree_raw_bytes, object_count FROM {ADMISSION_PUBLISH_TABLE} \
                 WHERE reservation_id = $1"
            ),
            [sea_orm::Value::from(publish_id.to_owned())],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    let raw: i64 = publish
        .try_get("", "commit_tree_raw_bytes")
        .map_err(|_| admission_rejected())?;
    let objects: i64 = publish
        .try_get("", "object_count")
        .map_err(|_| admission_rejected())?;
    let admission = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "SELECT data_coefficient, wal_coefficient, data_fixed_bytes, \
                        data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes \
                 FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"
            ),
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    let data_coefficient: Option<i32> = admission
        .try_get("", "data_coefficient")
        .map_err(|_| admission_rejected())?;
    let wal_coefficient: Option<i32> = admission
        .try_get("", "wal_coefficient")
        .map_err(|_| admission_rejected())?;
    let data_fixed: Option<i64> = admission
        .try_get("", "data_fixed_bytes")
        .map_err(|_| admission_rejected())?;
    let data_per_object: Option<i64> = admission
        .try_get("", "data_per_object_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_fixed: Option<i64> = admission
        .try_get("", "wal_fixed_bytes")
        .map_err(|_| admission_rejected())?;
    let wal_per_object: Option<i64> = admission
        .try_get("", "wal_per_object_bytes")
        .map_err(|_| admission_rejected())?;
    let (
        Some(data_coefficient),
        Some(wal_coefficient),
        Some(data_fixed),
        Some(data_per_object),
        Some(wal_fixed),
        Some(wal_per_object),
    ) = (
        data_coefficient,
        wal_coefficient,
        data_fixed,
        data_per_object,
        wal_fixed,
        wal_per_object,
    )
    else {
        return Err(admission_rejected());
    };
    let data_add = if outcome == PublishOutcome::Commit {
        raw.saturating_mul(i64::from(data_coefficient))
            .saturating_add(objects.saturating_mul(data_per_object))
            .saturating_add(data_fixed)
    } else {
        0
    };
    let wal_add = raw
        .saturating_mul(i64::from(wal_coefficient))
        .saturating_add(objects.saturating_mul(wal_per_object))
        .saturating_add(wal_fixed);
    txn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "UPDATE {ADMISSION_TABLE} SET
                data_unconfirmed_bytes = coalesce(data_unconfirmed_bytes, 0) + $1,
                wal_unconfirmed_bytes = coalesce(wal_unconfirmed_bytes, 0) + $2
             WHERE singleton"
        ),
        [
            sea_orm::Value::from(data_add),
            sea_orm::Value::from(wal_add),
        ],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    Ok(())
}

/// Operator statement that the WAL directory has reflected the recorded
/// unconfirmed bytes. The singleton is locked; no directory is read.
pub async fn acknowledge_wal_reflected(
    db: &DatabaseConnection,
    wal_reflected_bytes: i64,
) -> Result<(), MegaError> {
    if wal_reflected_bytes < 0 {
        return Err(MegaError::Traces(TracesError::InvalidParameter));
    }
    let txn = db.begin().await?;
    txn.execute_raw(Statement::from_string(
        DbBackend::Postgres,
        format!("SELECT 1 FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"),
    ))
    .await
    .map_err(|_| admission_rejected())?;
    txn.execute_raw(Statement::from_sql_and_values(
        DbBackend::Postgres,
        format!(
            "UPDATE {ADMISSION_TABLE} \
             SET wal_unconfirmed_bytes = 0, wal_seen_directory_bytes = $1 WHERE singleton"
        ),
        [sea_orm::Value::from(wal_reflected_bytes)],
    ))
    .await
    .map_err(|_| admission_rejected())?;
    txn.commit().await?;
    Ok(())
}

/// Whether this publish's advisory lock is still granted in `pg_locks`.
pub async fn publish_lock_held<C>(conn: &C, publish_id: &str) -> Result<bool, MegaError>
where
    C: ConnectionTrait,
{
    let row = conn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT count(*)::bigint AS v FROM pg_locks \
             WHERE locktype = 'advisory' AND granted \
               AND classid = ((hashtext($1)::bigint) & 4294967295)::oid \
               AND objid = ((hashtext('mega2-admission')::bigint) & 4294967295)::oid",
            [sea_orm::Value::from(publish_id.to_owned())],
        ))
        .await
        .map_err(|_| admission_rejected())?
        .ok_or_else(admission_rejected)?;
    let count: i64 = row.try_get("", "v").map_err(|_| admission_rejected())?;
    Ok(count > 0)
}

/// Recover unfinished publish rows while the singleton is locked.
///
/// A still-held advisory lock keeps the row unfinished. A vanished lock with a
/// journal id that names an existing `trace_ref_update` row is a commit; a
/// vanished lock with `started` true is a rollback; otherwise it is a cancel.
pub async fn recover_finished_publishes(db: &DatabaseConnection) -> Result<u64, MegaError> {
    let txn = db.begin().await?;
    txn.execute_raw(Statement::from_string(
        DbBackend::Postgres,
        format!("SELECT 1 FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"),
    ))
    .await
    .map_err(|_| admission_rejected())?;
    let rows = txn
        .query_all_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "SELECT reservation_id, journal_id, started FROM {ADMISSION_PUBLISH_TABLE} \
                 WHERE status = 'pending' ORDER BY reservation_id"
            ),
        ))
        .await
        .map_err(|_| admission_rejected())?;
    let mut finished = 0_u64;
    for row in rows {
        let publish_id: String = row
            .try_get("", "reservation_id")
            .map_err(|_| admission_rejected())?;
        let journal_id: Option<String> = row
            .try_get("", "journal_id")
            .map_err(|_| admission_rejected())?;
        let _started: bool = row
            .try_get("", "started")
            .map_err(|_| admission_rejected())?;
        if publish_lock_held(&txn, &publish_id).await? {
            continue;
        }
        let commit_journal = match journal_id.as_deref() {
            Some(journal) => txn
                .query_one_raw(Statement::from_sql_and_values(
                    DbBackend::Postgres,
                    "SELECT 1 FROM trace_ref_update WHERE id = $1",
                    [sea_orm::Value::from(journal.to_owned())],
                ))
                .await
                .map_err(|_| admission_rejected())?
                .is_some(),
            None => false,
        };
        if journal_id.is_some() && !commit_journal {
            // A vanished lock with a journal id that is not this commit stays
            // unfinished; it cannot be proven either way.
            continue;
        }
        let outcome = if commit_journal {
            PublishOutcome::Commit
        } else if _started {
            PublishOutcome::Rollback
        } else {
            PublishOutcome::Cancel
        };
        let updated = txn
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!(
                    "UPDATE {ADMISSION_PUBLISH_TABLE} \
                     SET status = 'finished', finished_at = clock_timestamp() \
                     WHERE reservation_id = $1 AND status = 'pending'"
                ),
                [sea_orm::Value::from(publish_id.clone())],
            ))
            .await
            .map_err(|_| admission_rejected())?;
        if updated.rows_affected() > 0 {
            add_unconfirmed_locked(&txn, &publish_id, outcome).await?;
            finished += 1;
        }
    }
    if finished > 0 {
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} SET last_finished_at = greatest(
                    coalesce(last_finished_at, to_timestamp(0)), clock_timestamp())
                 WHERE singleton"
            ),
        ))
        .await
        .map_err(|_| admission_rejected())?;
    }
    txn.commit().await?;
    Ok(finished)
}

/// Delete expired reservation rows and subtract each row's counted bytes once.
/// The singleton row is locked before any reservation row. A row held by
/// another transaction stays. A missing row is not subtracted again.
/// This does not read typed rows or object storage, and it does not change
/// publish completion rows.
pub async fn reconcile_expired_reservations(
    db: &DatabaseConnection,
) -> Result<ReservationReconcile, MegaError> {
    let txn = db.begin().await?;
    let result = reconcile_expired_locked(&txn).await;
    match result {
        Ok(report) => {
            txn.commit().await?;
            Ok(report)
        }
        Err(error) => {
            txn.rollback().await?;
            Err(error)
        }
    }
}

async fn reconcile_expired_locked<C>(txn: &C) -> Result<ReservationReconcile, MegaError>
where
    C: ConnectionTrait,
{
    let locked = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!("SELECT reserved_bytes FROM {ADMISSION_TABLE} WHERE singleton FOR UPDATE"),
        ))
        .await?;
    let Some(locked) = locked else {
        return Err(MegaError::Other(
            "traces admission singleton is missing".to_owned(),
        ));
    };
    let current = locked
        .try_get::<Option<i64>>("", "reserved_bytes")?
        .unwrap_or(0);
    let removed = txn
        .query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "WITH doomed AS (
                    SELECT stream_id, idempotency_key, oid, counted_bytes
                    FROM {RESERVATION_TABLE}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY stream_id, idempotency_key, oid
                    FOR UPDATE SKIP LOCKED
                    LIMIT {RESERVATION_RECONCILE_PAGE}
                 ), removed AS (
                    DELETE FROM {RESERVATION_TABLE} AS reservation
                    USING doomed
                    WHERE reservation.stream_id = doomed.stream_id
                      AND reservation.idempotency_key = doomed.idempotency_key
                      AND reservation.oid = doomed.oid
                    RETURNING doomed.counted_bytes
                 )
                 SELECT coalesce(sum(counted_bytes), 0)::bigint AS released,
                        count(*)::bigint AS deleted
                 FROM removed"
            ),
        ))
        .await?
        .ok_or_else(|| {
            MegaError::Other("traces reservation reconcile returned no row".to_owned())
        })?;
    let released: i64 = removed.try_get("", "released")?;
    let deleted: i64 = removed.try_get("", "deleted")?;
    if deleted == 0 {
        return Ok(ReservationReconcile {
            deleted_rows: 0,
            released_bytes: 0,
            reserved_total: current,
        });
    }
    let updated = txn
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            format!(
                "UPDATE {ADMISSION_TABLE} \
                 SET reserved_bytes = coalesce(reserved_bytes, 0) - $1 \
                 WHERE singleton \
                 RETURNING reserved_bytes"
            ),
            [sea_orm::Value::from(released)],
        ))
        .await?
        .ok_or_else(|| MegaError::Other("traces admission singleton is missing".to_owned()))?;
    Ok(ReservationReconcile {
        deleted_rows: deleted,
        released_bytes: released,
        reserved_total: updated.try_get("", "reserved_bytes")?,
    })
}

/// Database volume sample. The only argument is the data-volume probe id.
/// This statement does not read the application host disk.
pub const VOLUME_SAMPLE_SQL: &str =
    "SELECT free_bytes, used_bytes, sampled_at, volume_id FROM mega2_volume_sample($1)";

/// Bounded count of typed blob rows with no visible membership.
/// `$1` is the orphan threshold plus one.
pub const ORPHAN_BLOB_COUNT_SQL: &str = "SELECT count(*)::bigint AS v FROM (SELECT 1 FROM trace_git_object g WHERE g.object_type = 'blob' AND NOT EXISTS (SELECT 1 FROM trace_object o WHERE o.stream_id = g.stream_id AND o.oid COLLATE \"C\" = g.oid COLLATE \"C\" AND o.hash_kind COLLATE \"C\" = g.hash_kind COLLATE \"C\" AND o.visible = true) LIMIT $1) q";

const ARCHIVE_DELAY_SQL: &str = "SELECT COALESCE(floor(extract(epoch FROM (clock_timestamp() - last_archived_time)))::bigint, 0) AS v FROM pg_catalog.pg_stat_archiver";

const WAL_LSN_SQL: &str = "SELECT pg_current_wal_insert_lsn()::text AS v";

const WAL_INCREMENT_SQL: &str =
    "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::pg_lsn)::bigint AS v";

const SAMPLE_AGE_SQL: &str = "SELECT floor(extract(epoch FROM (clock_timestamp() - sample.sampled_at)))::bigint AS v FROM mega2_volume_sample($1) AS sample";

/// Operator limits for one import. Callers pass every field. There is no default.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ImportCapacityLimits {
    pub wal_increment_limit: i64,
    pub archive_delay_limit: i64,
    pub data_probe_id: String,
    pub data_free_floor: i64,
    pub sample_max_age_seconds: i64,
    pub orphan_threshold: i64,
}

/// Why the next import page must not start. The committed cursor stays put.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ImportPageStop {
    WalIncrement { increment: i64, limit: i64 },
    ArchiveDelay { delay_seconds: i64, limit: i64 },
    VolumeFree { free_bytes: i64, floor: i64 },
    ProbeFailed,
    OrphanRows { counted: i64, threshold: i64 },
}

/// Continue from the committed cursor, or stop before the next page.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ImportPageDecision {
    Continue { orphan_rows: i64 },
    Stop(ImportPageStop),
}

/// WAL baseline for one import. The first check records it and reports no growth.
#[derive(Debug, Default)]
pub struct ImportPageGuard {
    wal_mark: Option<String>,
}

impl ImportPageGuard {
    pub fn new() -> Self {
        Self { wal_mark: None }
    }

    /// Decide whether the next import page may start.
    /// `page_bytes` is the page payload size and is not the WAL limit.
    /// `object_store_free_bytes` is ignored, including when it is missing.
    pub async fn before_page(
        &mut self,
        db: &DatabaseConnection,
        limits: &ImportCapacityLimits,
        page_bytes: i64,
        object_store_free_bytes: Option<i64>,
    ) -> Result<ImportPageDecision, MegaError> {
        if page_bytes < 0 {
            return Err(MegaError::Traces(TracesError::InvalidParameter));
        }
        let _object_store_free_bytes = object_store_free_bytes;

        let sample = match read_volume_sample(db, &limits.data_probe_id).await? {
            Some(sample) => sample,
            None => return Ok(ImportPageDecision::Stop(ImportPageStop::ProbeFailed)),
        };
        if sample.volume_id != limits.data_probe_id {
            return Ok(ImportPageDecision::Stop(ImportPageStop::ProbeFailed));
        }
        let age = sample_age_seconds(db, &limits.data_probe_id).await?;
        if age > limits.sample_max_age_seconds {
            return Ok(ImportPageDecision::Stop(ImportPageStop::ProbeFailed));
        }
        if sample.free_bytes < limits.data_free_floor {
            return Ok(ImportPageDecision::Stop(ImportPageStop::VolumeFree {
                free_bytes: sample.free_bytes,
                floor: limits.data_free_floor,
            }));
        }

        let delay_seconds = archive_delay_seconds(db).await?;
        if delay_seconds > limits.archive_delay_limit {
            return Ok(ImportPageDecision::Stop(ImportPageStop::ArchiveDelay {
                delay_seconds,
                limit: limits.archive_delay_limit,
            }));
        }

        let increment = self.wal_increment(db).await?;
        if increment > limits.wal_increment_limit {
            return Ok(ImportPageDecision::Stop(ImportPageStop::WalIncrement {
                increment,
                limit: limits.wal_increment_limit,
            }));
        }

        let counted = count_orphan_typed_blobs(db, limits.orphan_threshold).await?;
        if counted > limits.orphan_threshold {
            return Ok(ImportPageDecision::Stop(ImportPageStop::OrphanRows {
                counted,
                threshold: limits.orphan_threshold,
            }));
        }
        Ok(ImportPageDecision::Continue {
            orphan_rows: counted,
        })
    }

    async fn wal_increment(&mut self, db: &DatabaseConnection) -> Result<i64, MegaError> {
        if let Some(mark) = &self.wal_mark {
            return scalar_i64_on(db, WAL_INCREMENT_SQL, [sea_orm::Value::from(mark.clone())])
                .await;
        }
        let mark = scalar_text(db, WAL_LSN_SQL).await?;
        self.wal_mark = Some(mark);
        Ok(0)
    }
}

/// Seconds since the last archived WAL, or 0 when archiving has no timestamp.
pub async fn archive_delay_seconds(db: &DatabaseConnection) -> Result<i64, MegaError> {
    scalar_i64_on(db, ARCHIVE_DELAY_SQL, []).await
}

/// Count typed blob rows that have no visible membership, stopping at `threshold + 1`.
pub async fn count_orphan_typed_blobs(
    db: &DatabaseConnection,
    threshold: i64,
) -> Result<i64, MegaError> {
    let limit = threshold.saturating_add(1);
    scalar_i64_on(db, ORPHAN_BLOB_COUNT_SQL, [sea_orm::Value::from(limit)]).await
}

pub struct VolumeSample {
    pub free_bytes: i64,
    pub used_bytes: i64,
    pub volume_id: String,
    pub sampled_at: chrono::DateTime<chrono::FixedOffset>,
}

async fn read_volume_sample(
    db: &DatabaseConnection,
    probe_id: &str,
) -> Result<Option<VolumeSample>, MegaError> {
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            VOLUME_SAMPLE_SQL,
            [probe_id.into()],
        ))
        .await?;
    let Some(row) = row else {
        return Ok(None);
    };
    let _used_bytes: i64 = row.try_get("", "used_bytes")?;
    let sampled_at: chrono::DateTime<chrono::FixedOffset> = row.try_get("", "sampled_at")?;
    Ok(Some(VolumeSample {
        free_bytes: row.try_get("", "free_bytes")?,
        used_bytes: row.try_get("", "used_bytes")?,
        volume_id: row.try_get("", "volume_id")?,
        sampled_at,
    }))
}

async fn sample_age_seconds(db: &DatabaseConnection, probe_id: &str) -> Result<i64, MegaError> {
    scalar_i64_on(db, SAMPLE_AGE_SQL, [probe_id.into()]).await
}

async fn scalar_text(db: &DatabaseConnection, sql: &str) -> Result<String, MegaError> {
    let row = db
        .query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
        .await?
        .ok_or_else(|| MegaError::Other("traces import probe returned no row".to_owned()))?;
    Ok(row.try_get("", "v")?)
}

async fn scalar_i64_on(
    db: &DatabaseConnection,
    sql: &str,
    values: impl IntoIterator<Item = sea_orm::Value>,
) -> Result<i64, MegaError> {
    let values: Vec<sea_orm::Value> = values.into_iter().collect();
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            sql,
            values,
        ))
        .await?
        .ok_or_else(|| MegaError::Other("traces import probe returned no row".to_owned()))?;
    Ok(row.try_get("", "v")?)
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use futures::StreamExt;
    use sea_orm::{TransactionTrait, sqlx};
    use uuid::Uuid;

    use super::*;
    use crate::{
        common::errors::{MegaError, TracesError},
        jupiter::{
            migration::apply_migrations, service::trace_object_service::TraceObjectService,
            storage::object_storage::mock_object_storage, tests::test_db_connection,
        },
    };

    const KINDS: [&str; 2] = ["sha1", "sha256"];

    async fn database() -> (tempfile::TempDir, sea_orm::DatabaseConnection) {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false).await.expect("migrations");
        (temp, db)
    }

    fn assert_payload(object_type: &str, raw: &[u8], stored: &[u8]) {
        assert_eq!(stored, raw);
        let header = format!("{object_type} {}\0", raw.len());
        assert!(
            !stored.starts_with(header.as_bytes()),
            "stored raw includes the git header"
        );
    }

    async fn roundtrip(db: &sea_orm::DatabaseConnection, object_type: &str, raw: &[u8]) {
        let objects = TraceObjectService::new(mock_object_storage());
        for kind in KINDS {
            let stream = Uuid::new_v4().to_string();
            let deadline = Instant::now() + Duration::from_secs(5);
            let row = objects
                .write_typed_object(db, &stream, kind, object_type, raw, deadline)
                .await
                .expect("write");
            let oid = trace_object_storage::git_object_oid(kind, object_type, raw).expect("oid");
            assert_eq!(row.oid, oid);
            assert_eq!(row.size_bytes, raw.len() as i64);
            let stored = row.raw_bytes.expect("commit or tree raw");
            assert_payload(object_type, raw, &stored);
            let again = objects
                .write_typed_object(db, &stream, kind, object_type, raw, deadline)
                .await
                .expect("same bytes are idempotent");
            assert_eq!(again.raw_bytes.as_deref(), Some(raw));
            assert_eq!(again.oid, oid);
        }
    }

    #[tokio::test]
    async fn trace_typed_reservation_hold() {
        use sea_orm::TransactionTrait;

        let (_temp, db) = database().await;
        db.execute_unprepared(
            "INSERT INTO trace_typed_admission (
                singleton, reserved_bytes, reserved_byte_limit, archive_gate,
                data_probe_id, wal_probe_id, probe_fresh_seconds,
                instance_limit, wal_coefficient, external_wal_bytes,
                data_coefficient, external_data_bytes, data_free_bytes, wal_free_bytes,
                data_fixed_bytes, data_per_object_bytes, wal_fixed_bytes, wal_per_object_bytes
             ) VALUES (true, 0, 1000, 'closed', 'p', 'q', 3600, 1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0)",
        )
        .await
        .expect("admission row");
        let oid = "a".repeat(40);
        let commit =
            reserve_in_flight_typed_bytes(&db, "stream", "idem", &oid, "sha1", "commit", 120)
                .await
                .expect("commit reservation");
        assert!(commit.inserted);
        assert_eq!(commit.counted_bytes, 120);
        assert_eq!(commit.reserved_total, 120);
        let blob_oid = "b".repeat(40);
        let blob =
            reserve_in_flight_typed_bytes(&db, "stream", "idem", &blob_oid, "sha1", "blob", 999)
                .await
                .expect("blob reservation");
        assert!(blob.inserted);
        assert_eq!(blob.counted_bytes, 0);
        assert_eq!(blob.reserved_total, 120);
        // A repeat of the same identity does not add again.
        let again =
            reserve_in_flight_typed_bytes(&db, "stream", "idem", &oid, "sha1", "commit", 120)
                .await
                .expect("repeat reservation");
        assert!(!again.inserted);
        assert_eq!(again.counted_bytes, 120);

        // A typed row inserted inside the publish transaction rolls back with it.
        let txn = db.begin().await.expect("txn");
        crate::jupiter::storage::trace_typed_storage::insert_git_object(
            &txn,
            "stream",
            "sha1",
            &oid,
            "commit",
            3,
            Some(b"raw".to_vec()),
        )
        .await
        .expect("typed insert");
        txn.rollback().await.expect("rollback");
        let row = read_git_object(&db, "stream", "sha1", &oid)
            .await
            .expect("read typed");
        assert!(row.is_none(), "rollback leaves no typed row");
    }

    #[tokio::test]
    async fn trace_typed_raw_empty_tree() {
        let (_temp, db) = database().await;
        roundtrip(&db, "tree", b"").await;
    }

    #[tokio::test]
    async fn trace_typed_raw_binary_tree() {
        let (_temp, db) = database().await;
        let mut raw = b"100644 bin".to_vec();
        raw.push(0xff);
        raw.push(0);
        raw.extend_from_slice(&[0xab, 0xcd, 0xef, 0x01]);
        roundtrip(&db, "tree", &raw).await;
    }

    #[tokio::test]
    async fn trace_typed_raw_multiline_commit() {
        let (_temp, db) = database().await;
        let raw = b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\nauthor A <a@b> 0 +0000\ncommitter A <a@b> 0 +0000\n\nsubject\n\nbody\n";
        roundtrip(&db, "commit", raw).await;
    }

    #[tokio::test]
    async fn trace_typed_raw_crlf() {
        let (_temp, db) = database().await;
        let raw = b"tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904\r\nauthor A <a@b> 0 +0000\r\ncommitter A <a@b> 0 +0000\r\n\r\nsubject\r\n";
        assert!(raw.windows(2).any(|pair| pair == b"\r\n"));
        roundtrip(&db, "commit", raw).await;
    }

    #[tokio::test]
    async fn trace_typed_raw_non_utf8() {
        let (_temp, db) = database().await;
        let mut raw = b"tree abc\n\n".to_vec();
        raw.push(0xff);
        raw.push(0xfe);
        assert!(std::str::from_utf8(&raw).is_err());
        roundtrip(&db, "commit", &raw).await;
    }

    #[tokio::test]
    async fn trace_typed_conflicting_identity_is_immutable() {
        let (_temp, db) = database().await;
        let store = mock_object_storage();
        let objects = TraceObjectService::new(store.clone());
        for kind in KINDS {
            let stream = Uuid::new_v4().to_string();
            let body = b"blob-body-\xff";
            let deadline = Instant::now() + Duration::from_secs(5);
            let row = objects
                .write_typed_object(&db, &stream, kind, "blob", body, deadline)
                .await
                .expect("blob witness");
            let oid = trace_object_storage::git_object_oid(kind, "blob", body).expect("blob oid");
            assert_eq!(row.oid, oid);
            assert_eq!(row.size_bytes, body.len() as i64);
            assert!(
                row.raw_bytes.is_none(),
                "blob body is not stored in the database"
            );
            let key = trace_object_storage::object_key(&stream, kind, &oid).expect("final key");
            assert!(key.key.contains("/objects/"));
            assert!(!key.key.contains("/staging/"));
            let (mut ignored, meta) = store.inner.get_stream(&key).await.expect("final object");
            while ignored.next().await.is_some() {}
            assert_eq!(meta.size, body.len() as i64);
            assert_eq!(
                meta.content_type.as_deref(),
                Some("application/octet-stream")
            );
            let stored = objects
                .get_raw(&stream, kind, &oid)
                .await
                .expect("read body")
                .expect("body");
            assert_eq!(stored, body);
            let again = objects
                .write_typed_object(&db, &stream, kind, "blob", body, deadline)
                .await
                .expect("same blob is idempotent");
            assert!(again.raw_bytes.is_none());
            assert_eq!(again.size_bytes, body.len() as i64);

            let conflict_stream = Uuid::new_v4().to_string();
            let conflict_body = b"other-blob";
            let conflict_oid =
                trace_object_storage::git_object_oid(kind, "blob", conflict_body).expect("oid");
            insert_git_object(&db, &conflict_stream, kind, &conflict_oid, "blob", 0, None)
                .await
                .expect("plant conflicting witness");
            let err = objects
                .write_typed_object(&db, &conflict_stream, kind, "blob", conflict_body, deadline)
                .await
                .expect_err("conflicting blob keeps the original witness");
            assert!(matches!(
                err,
                MegaError::Traces(TracesError::ObjectIntegrity)
            ));
            let kept = read_git_object(&db, &conflict_stream, kind, &conflict_oid)
                .await
                .expect("read")
                .expect("row");
            assert_eq!(kept.size_bytes, 0);
            assert!(kept.raw_bytes.is_none());
            assert!(
                objects
                    .get_raw(&conflict_stream, kind, &conflict_oid)
                    .await
                    .expect("read")
                    .is_none(),
                "conflict does not write the blob body"
            );

            let payload = b"payload-v1";
            let tree_oid =
                trace_object_storage::git_object_oid(kind, "tree", payload).expect("tree oid");
            insert_git_object(
                &db,
                &conflict_stream,
                kind,
                &tree_oid,
                "tree",
                3,
                Some(b"old".to_vec()),
            )
            .await
            .expect("plant conflicting tree");
            let limit = Instant::now() + Duration::from_secs(2);
            let err = objects
                .write_typed_object(&db, &conflict_stream, kind, "tree", payload, limit)
                .await
                .expect_err("conflicting tree keeps the original raw");
            assert!(
                Instant::now() < limit,
                "conflict recheck returned after the deadline"
            );
            assert!(matches!(
                err,
                MegaError::Traces(TracesError::ObjectIntegrity)
            ));
            let kept = read_git_object(&db, &conflict_stream, kind, &tree_oid)
                .await
                .expect("read")
                .expect("row");
            assert_eq!(kept.raw_bytes.as_deref(), Some(b"old".as_slice()));

            let expired = Instant::now()
                .checked_sub(Duration::from_secs(1))
                .expect("deadline in the past");
            let err = objects
                .write_typed_object(&db, &conflict_stream, kind, "tree", payload, expired)
                .await
                .expect_err("expired deadline");
            assert!(matches!(err, MegaError::Traces(TracesError::QueryTimeout)));
            let kept = read_git_object(&db, &conflict_stream, kind, &tree_oid)
                .await
                .expect("read")
                .expect("row");
            assert_eq!(kept.raw_bytes.as_deref(), Some(b"old".as_slice()));
        }
    }

    #[tokio::test]
    async fn trace_typed_batch_and_permit_bounds() {
        let one = TypedBatchObject { raw_bytes: 1 };
        let many = vec![one; TYPED_WRITE_BATCH_MAX_OBJECTS + 1];
        let batches = split_typed_write_batches(&many).expect("object batches");
        assert_eq!(batches[0].len(), TYPED_WRITE_BATCH_MAX_OBJECTS);
        assert!(
            batches
                .iter()
                .all(|batch| batch.len() <= TYPED_WRITE_BATCH_MAX_OBJECTS)
        );

        let mib = 1024 * 1024;
        let ordinary = vec![TypedBatchObject { raw_bytes: mib }; 17];
        let batches = split_typed_write_batches(&ordinary).expect("byte batches");
        for batch in &batches {
            let bytes: u64 = ordinary[batch.clone()]
                .iter()
                .map(|item| item.raw_bytes)
                .sum();
            assert!(bytes <= TYPED_WRITE_BATCH_MAX_BYTES);
        }
        assert_eq!(batches[0].len(), 16);

        let legal = crate::config::TracesProtocolLimits::MAX_OBJECT_BYTES;
        let large = [
            TypedBatchObject {
                raw_bytes: TYPED_WRITE_BATCH_MAX_BYTES + 1,
            },
            one,
        ];
        let batches = split_typed_write_batches(&large).expect("large object");
        assert_eq!(batches.len(), 2);
        assert_eq!(batches[0].len(), 1);
        assert_eq!(
            large[batches[0].clone()][0].raw_bytes,
            TYPED_WRITE_BATCH_MAX_BYTES + 1
        );
        let max_object = [TypedBatchObject { raw_bytes: legal }];
        assert_eq!(
            split_typed_write_batches(&max_object).expect("max").len(),
            1
        );
        assert!(
            split_typed_write_batches(&[TypedBatchObject {
                raw_bytes: legal + 1,
            }])
            .is_err()
        );

        assert_eq!(
            instance_write_permits().capacity(),
            TYPED_WRITE_PERMITS_PER_INSTANCE
        );
        let permits = TypedWritePermits::new(TYPED_WRITE_PERMITS_PER_INSTANCE);
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut held = Vec::new();
        for _ in 0..TYPED_WRITE_PERMITS_PER_INSTANCE {
            held.push(permits.acquire_publish(deadline).await.expect("permit"));
        }
        assert_eq!(permits.held(), 4);
        let fifth = Instant::now() + Duration::from_millis(40);
        let outcome = permits.acquire_publish(fifth).await;
        assert!(
            matches!(outcome, Err(MegaError::Traces(TracesError::QueryTimeout))),
            "fifth permit"
        );
        assert!(Instant::now() < fifth + Duration::from_millis(500));
        assert_eq!(permits.held(), 4);
        for permit in held {
            permit.release();
        }
        assert_eq!(permits.held(), 0);

        permits
            .with_import_permit(deadline, || async { Ok::<_, MegaError>(()) })
            .await
            .expect("import page");
        assert_eq!(permits.held(), 0, "normal completion releases the permit");
        let err = permits
            .with_import_permit(deadline, || async {
                Err::<(), _>(MegaError::Traces(TracesError::ObjectIntegrity))
            })
            .await
            .expect_err("import error");
        assert!(matches!(
            err,
            MegaError::Traces(TracesError::ObjectIntegrity)
        ));
        assert_eq!(permits.held(), 0, "an error releases the permit");

        let pool = Arc::new(TypedWritePermits::new(TYPED_WRITE_PERMITS_PER_INSTANCE));
        let worker = Arc::clone(&pool);
        let task = tokio::spawn(async move {
            worker
                .with_import_permit(Instant::now() + Duration::from_secs(30), || {
                    std::future::pending::<Result<(), MegaError>>()
                })
                .await
        });
        tokio::time::timeout(Duration::from_secs(2), async {
            while pool.held() == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("import permit acquired");
        task.abort();
        let _ = task.await;
        tokio::time::timeout(Duration::from_secs(2), async {
            while pool.held() != 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("cancel releases the permit");

        let publish = permits.acquire_publish(deadline).await.expect("publish");
        assert_eq!(permits.held(), 1);
        let over_objects = vec![one; 513];
        let batches = split_typed_write_batches(&over_objects).expect("513 objects");
        assert!(over_objects.len() > 512);
        assert!(batches.len() > 1);
        assert!(
            batches
                .iter()
                .all(|batch| batch.len() <= TYPED_WRITE_BATCH_MAX_OBJECTS)
        );
        let over_bytes = vec![
            TypedBatchObject {
                raw_bytes: TYPED_WRITE_BATCH_MAX_BYTES,
            };
            5
        ];
        let batches = split_typed_write_batches(&over_bytes).expect("80MiB");
        let total: u64 = over_bytes.iter().map(|item| item.raw_bytes).sum();
        assert!(total > 64 * 1024 * 1024);
        assert_eq!(batches.len(), 5);
        assert_eq!(permits.held(), 1, "later batches reuse the first permit");
        drop(begin_publish_prewrite(&permits).await);
        assert_eq!(permits.held(), 2, "prewrite return does not release");
        publish.release();

        assert_eq!(
            instance_read_permits().capacity(),
            TYPED_READ_PERMITS_PER_INSTANCE
        );
        let write_held = permits.held();
        let deadline = Instant::now() + Duration::from_secs(2);
        let reads = TypedReadPermits::new(TYPED_READ_PERMITS_PER_INSTANCE);
        let mut read_held = Vec::new();
        for _ in 0..TYPED_READ_PERMITS_PER_INSTANCE {
            read_held.push(reads.acquire_read(deadline).await.expect("read permit"));
        }
        assert_eq!(reads.held(), 4);
        assert_eq!(
            permits.held(),
            write_held,
            "read permits do not consume write permits"
        );
        let still_write = permits
            .acquire_publish(deadline)
            .await
            .expect("write pool still has a slot");
        assert_eq!(permits.held(), write_held + 1);
        still_write.release();
        assert_eq!(permits.held(), write_held);
        let fifth_read = Instant::now() + Duration::from_millis(40);
        let outcome = reads.acquire_read(fifth_read).await;
        assert!(
            matches!(outcome, Err(MegaError::Traces(TracesError::QueryTimeout))),
            "fifth read permit"
        );
        assert_eq!(reads.held(), 4);
        assert_eq!(permits.held(), write_held);
        drop(read_held);
        assert_eq!(reads.held(), 0);
        assert_eq!(
            permits.held(),
            write_held,
            "releasing read permits leaves the write count unchanged"
        );

        reads
            .with_read_permit(deadline, || async { Ok::<_, MegaError>(()) })
            .await
            .expect("read page");
        assert_eq!(
            reads.held(),
            0,
            "normal completion releases the read permit"
        );
        assert_eq!(permits.held(), write_held);
        let err = reads
            .with_read_permit(deadline, || async {
                Err::<(), _>(MegaError::Traces(TracesError::ObjectIntegrity))
            })
            .await
            .expect_err("read error");
        assert!(matches!(
            err,
            MegaError::Traces(TracesError::ObjectIntegrity)
        ));
        assert_eq!(reads.held(), 0, "an error releases the read permit");
        assert_eq!(permits.held(), write_held);

        let read_pool = Arc::new(TypedReadPermits::new(TYPED_READ_PERMITS_PER_INSTANCE));
        let read_worker = Arc::clone(&read_pool);
        let read_task = tokio::spawn(async move {
            read_worker
                .with_read_permit(Instant::now() + Duration::from_secs(30), || {
                    std::future::pending::<Result<(), MegaError>>()
                })
                .await
        });
        tokio::time::timeout(Duration::from_secs(2), async {
            while read_pool.held() == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("read permit acquired");
        read_task.abort();
        let _ = read_task.await;
        tokio::time::timeout(Duration::from_secs(2), async {
            while read_pool.held() != 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("cancel releases the read permit");
        assert_eq!(permits.held(), write_held);
    }

    async fn scalar_i64(db: &sea_orm::DatabaseConnection, sql: &str) -> i64 {
        db.query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .expect("query")
            .expect("row")
            .try_get("", "v")
            .expect("i64")
    }

    async fn scalar_bool(db: &sea_orm::DatabaseConnection, sql: &str) -> bool {
        db.query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .expect("query")
            .expect("row")
            .try_get("", "v")
            .expect("bool")
    }

    async fn catalog_strings(db: &sea_orm::DatabaseConnection, sql: &str) -> Vec<String> {
        db.query_all_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .expect("query")
            .into_iter()
            .map(|row| row.try_get("", "v").expect("text"))
            .collect()
    }

    fn unchanged_admission_sql() -> String {
        let checks: Vec<String> =
            crate::jupiter::storage::trace_typed_admission_storage::ADMISSION_COLUMNS
                .iter()
                .filter(|column| **column != "reserved_bytes")
                .map(|column| format!("{column} IS NULL"))
                .collect();
        format!(
            "SELECT ({}) AS v FROM trace_typed_admission",
            checks.join(" AND ")
        )
    }

    async fn cursor_identity(db: &sea_orm::DatabaseConnection) -> (i64, String, String, String) {
        let count = scalar_i64(
            db,
            "SELECT count(*)::bigint AS v FROM trace_typed_import_cursor",
        )
        .await;
        let row = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT stream_id AS a, hash_kind AS b, oid AS c \
                 FROM trace_typed_import_cursor",
            ))
            .await
            .expect("cursor")
            .expect("cursor row");
        (
            count,
            row.try_get("", "a").expect("stream"),
            row.try_get("", "b").expect("kind"),
            row.try_get("", "c").expect("oid"),
        )
    }

    async fn reservation_count(db: &sea_orm::DatabaseConnection) -> i64 {
        scalar_i64(
            db,
            "SELECT count(*)::bigint AS v FROM trace_typed_reservation",
        )
        .await
    }

    fn assert_no_dsn(err: &MegaError) {
        let rendered = err.to_string();
        assert!(!rendered.contains("postgres://"), "{rendered}");
    }

    async fn insert_membership(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        visible: bool,
    ) {
        use chrono::Utc;
        use sea_orm::ActiveModelTrait;
        let now = Utc::now().fixed_offset();
        let principal_id = Uuid::new_v4().to_string();
        let target_id = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(principal_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("principal");
        crate::callisto::trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/team/{target_id}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("target");
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream_id.to_owned()),
            principal_id: Set(principal_id),
            target_id: Set(target_id),
            source_repo_id: Set("source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set(hash_kind.to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("stream");
        crate::callisto::trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.to_owned()),
            hash_kind: Set(hash_kind.to_owned()),
            oid: Set(oid.to_owned()),
            visible: Set(visible),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("object");
    }

    async fn insert_object(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        visible: bool,
    ) {
        use chrono::Utc;
        use sea_orm::ActiveModelTrait;
        crate::callisto::trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.to_owned()),
            hash_kind: Set(hash_kind.to_owned()),
            oid: Set(oid.to_owned()),
            visible: Set(visible),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(db)
        .await
        .expect("object");
    }

    #[tokio::test]
    async fn trace_typed_capacity_probe() {
        let (_temp, db) = database().await;
        let timeout = i64::try_from(crate::config::TracesProtocolLimits::INGEST_TIMEOUT_SECONDS)
            .expect("timeout fits i64");
        let primary_key = catalog_strings(
            &db,
            "SELECT a.attname AS v \
             FROM pg_index i \
             JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey) \
             WHERE i.indrelid = 'trace_typed_reservation'::regclass AND i.indisprimary \
             ORDER BY array_position(i.indkey, a.attnum)",
        )
        .await;
        assert_eq!(
            primary_key,
            vec![
                "stream_id".to_owned(),
                "idempotency_key".to_owned(),
                "oid".to_owned()
            ]
        );

        let cursor_stream = Uuid::new_v4().to_string();
        let cursor_oid = "cursor-oid".to_owned();
        crate::callisto::trace_typed_import_cursor::ActiveModel {
            stream_id: Set(cursor_stream.clone()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(cursor_oid.clone()),
        }
        .insert(&db)
        .await
        .expect("cursor");
        let cursor_before = cursor_identity(&db).await;

        let stream_id = Uuid::new_v4().to_string();
        let visible_oid = "visible-object";
        let hidden_oid = "hidden-object";
        insert_membership(&db, &stream_id, "sha1", visible_oid, true).await;
        insert_object(&db, &stream_id, "sha1", hidden_oid, false).await;

        let missing = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "missing-singleton",
            hidden_oid,
            "sha1",
            "commit",
            40,
        )
        .await
        .expect_err("missing singleton");
        assert!(matches!(
            missing,
            MegaError::Other(ref message) if message == "traces admission singleton is missing"
        ));
        assert_no_dsn(&missing);
        assert_eq!(reservation_count(&db).await, 0);
        assert_eq!(cursor_identity(&db).await, cursor_before);

        let negative = reserve_in_flight_typed_bytes(
            &db, &stream_id, "negative", hidden_oid, "sha1", "commit", -1,
        )
        .await
        .expect_err("negative bytes");
        assert!(matches!(
            negative,
            MegaError::Traces(TracesError::InvalidParameter)
        ));
        assert_no_dsn(&negative);
        let empty = reserve_in_flight_typed_bytes(&db, "", "empty", hidden_oid, "sha1", "tree", 1)
            .await
            .expect_err("empty stream");
        assert!(matches!(
            empty,
            MegaError::Traces(TracesError::InvalidParameter)
        ));
        assert_eq!(reservation_count(&db).await, 0);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            0
        );

        crate::callisto::trace_typed_admission::ActiveModel {
            singleton: Set(true),
            ..Default::default()
        }
        .insert(&db)
        .await
        .expect("singleton");
        assert!(scalar_bool(&db, &unchanged_admission_sql()).await);
        assert!(
            scalar_bool(
                &db,
                "SELECT reserved_bytes IS NULL AS v FROM trace_typed_admission",
            )
            .await
        );

        let visible = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "visible-key",
            visible_oid,
            "sha1",
            "commit",
            1_000,
        )
        .await
        .expect("visible object");
        assert!(!visible.inserted);
        assert_eq!(visible.counted_bytes, 0);
        assert_eq!(visible.reserved_total, 0);
        assert_eq!(reservation_count(&db).await, 0);
        assert!(
            scalar_bool(
                &db,
                "SELECT reserved_bytes IS NULL AS v FROM trace_typed_admission",
            )
            .await,
            "a visible object does not write the singleton"
        );

        let before_epoch = scalar_i64(
            &db,
            "SELECT extract(epoch FROM clock_timestamp())::bigint AS v",
        )
        .await;
        let first = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "publish-1",
            hidden_oid,
            "sha1",
            "commit",
            40,
        )
        .await
        .expect("first reservation");
        assert!(first.inserted);
        assert_eq!(first.counted_bytes, 40);
        assert_eq!(first.reserved_total, 40);
        let stored_id = Uuid::parse_str(&first.reservation_id).expect("reservation uuid");
        assert_eq!(stored_id.get_version(), Some(uuid::Version::Random));
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT stream_id, idempotency_key, oid, reservation_id, counted_bytes, \
                        extract(epoch FROM expires_at)::bigint AS expires_epoch \
                 FROM trace_typed_reservation \
                 WHERE stream_id = $1 AND idempotency_key = $2 AND oid = $3",
                [
                    sea_orm::Value::from(stream_id.clone()),
                    sea_orm::Value::from("publish-1".to_owned()),
                    sea_orm::Value::from(hidden_oid.to_owned()),
                ],
            ))
            .await
            .expect("row query")
            .expect("reservation row");
        assert_eq!(row.try_get::<String>("", "stream_id").unwrap(), stream_id);
        assert_eq!(
            row.try_get::<String>("", "idempotency_key").unwrap(),
            "publish-1"
        );
        assert_eq!(row.try_get::<String>("", "oid").unwrap(), hidden_oid);
        assert_eq!(
            row.try_get::<String>("", "reservation_id").unwrap(),
            first.reservation_id
        );
        assert_eq!(row.try_get::<i64>("", "counted_bytes").unwrap(), 40);
        let expires_epoch: i64 = row.try_get("", "expires_epoch").unwrap();
        let delta = expires_epoch - before_epoch;
        assert!(
            delta >= timeout && delta <= timeout + 30,
            "expires_at delta {delta} seconds, timeout {timeout}"
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT reserved_bytes::bigint AS v FROM trace_typed_admission",
            )
            .await,
            40
        );
        assert!(scalar_bool(&db, &unchanged_admission_sql()).await);

        let retry = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "publish-1",
            hidden_oid,
            "sha1",
            "commit",
            80,
        )
        .await
        .expect("existing row");
        assert!(!retry.inserted);
        assert_eq!(retry.reservation_id, first.reservation_id);
        assert_eq!(retry.counted_bytes, 40);
        assert_eq!(retry.reserved_total, 40);
        assert_eq!(reservation_count(&db).await, 1);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT reserved_bytes::bigint AS v FROM trace_typed_admission",
            )
            .await,
            40
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT extract(epoch FROM expires_at)::bigint AS v FROM trace_typed_reservation",
            )
            .await,
            expires_epoch
        );

        let other_key = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "publish-2",
            hidden_oid,
            "sha1",
            "tree",
            7,
        )
        .await
        .expect("other idempotency key");
        assert!(other_key.inserted);
        assert_ne!(other_key.reservation_id, first.reservation_id);
        assert_eq!(other_key.counted_bytes, 7);
        assert_eq!(other_key.reserved_total, 47);

        let blob = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "blob-key",
            "blob-object",
            "sha1",
            "blob",
            5_000,
        )
        .await
        .expect("blob body is not counted");
        assert!(blob.inserted);
        assert_eq!(blob.counted_bytes, 0);
        assert_eq!(blob.reserved_total, 47);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT counted_bytes::bigint AS v FROM trace_typed_reservation \
                 WHERE idempotency_key = 'blob-key'",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT coalesce(sum(counted_bytes), 0)::bigint AS v \
                 FROM trace_typed_reservation",
            )
            .await,
            47
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT reserved_bytes::bigint AS v FROM trace_typed_admission",
            )
            .await,
            47
        );
        assert!(scalar_bool(&db, &unchanged_admission_sql()).await);
        assert_eq!(reservation_count(&db).await, 3);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM mega2_admission_publish",
            )
            .await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM mega2_volume_reading",
            )
            .await,
            0
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        assert_eq!(cursor_before.1, cursor_stream);
        assert_eq!(cursor_before.3, cursor_oid);

        let before_failure = reservation_count(&db).await;
        db.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            "DELETE FROM trace_typed_admission",
        ))
        .await
        .expect("remove singleton");
        let failed = reserve_in_flight_typed_bytes(
            &db,
            &stream_id,
            "should-not-land",
            "fresh-oid",
            "sha1",
            "commit",
            9,
        )
        .await
        .expect_err("singleton removed");
        assert!(matches!(failed, MegaError::Other(_)));
        assert_no_dsn(&failed);
        assert_eq!(reservation_count(&db).await, before_failure);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation \
                 WHERE idempotency_key = 'should-not-land'",
            )
            .await,
            0
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            0
        );

        assert_eq!(
            VOLUME_SAMPLE_SQL,
            "SELECT free_bytes, used_bytes, sampled_at, volume_id FROM mega2_volume_sample($1)"
        );
        let orphan_query = "SELECT 1 FROM trace_git_object g WHERE g.object_type = 'blob' AND NOT EXISTS (SELECT 1 FROM trace_object o WHERE o.stream_id = g.stream_id AND o.oid COLLATE \"C\" = g.oid COLLATE \"C\" AND o.hash_kind COLLATE \"C\" = g.hash_kind COLLATE \"C\" AND o.visible = true) LIMIT $1";
        assert!(ORPHAN_BLOB_COUNT_SQL.contains(orphan_query));
        assert!(!VOLUME_SAMPLE_SQL.contains("trace_typed_admission"));
        assert!(!ORPHAN_BLOB_COUNT_SQL.contains("trace_typed_admission"));
        assert!(!VOLUME_SAMPLE_SQL.contains("pg_ls_dir"));
        assert!(!VOLUME_SAMPLE_SQL.contains("pg_read_file"));
        let service = include_str!("../service/trace_typed_migration_service.rs");
        let marker = "pub async fn before_import_page";
        let start = service.find(marker).expect("import page gate");
        let body = &service[start..];
        let end = body[marker.len()..]
            .find("\npub async fn")
            .map(|index| index + marker.len())
            .unwrap_or(body.len());
        let body = &body[..end];
        assert!(body.contains("before_page"));
        assert!(!body.contains("std::fs"));
        assert!(!body.contains("trace_typed_admission"));
        assert!(!body.contains("format!"));

        let held_reservations = reservation_count(&db).await;
        assert!(
            held_reservations > 0,
            "reservation rows are not orphan rows"
        );
        assert_eq!(count_orphan_typed_blobs(&db, 10).await.expect("orphans"), 0);
        let body_oid = format!("{:040x}", 9u32);
        let store = mock_object_storage();
        crate::jupiter::storage::trace_object_storage::put_raw(
            &store,
            &stream_id,
            "sha1",
            &body_oid,
            b"rolled-back-body",
        )
        .await
        .expect("body prewrite");
        let txn = db.begin().await.expect("prewrite txn");
        txn.execute_raw(Statement::from_string(
            DbBackend::Postgres,
            format!(
                "INSERT INTO trace_git_object (
                    stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                 ) VALUES ('{stream_id}', 'sha1', '{body_oid}', 'blob', 1, NULL)"
            ),
        ))
        .await
        .expect("typed row in the prewrite transaction");
        txn.rollback().await.expect("roll back typed row");
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM trace_git_object WHERE oid = '{body_oid}'"
                ),
            )
            .await,
            0,
            "rolled back typed row is gone"
        );
        assert_eq!(
            crate::jupiter::storage::trace_object_storage::get_raw(
                &store, &stream_id, "sha1", &body_oid,
            )
            .await
            .expect("read body"),
            Some(b"rolled-back-body".to_vec()),
            "leftover object bytes stay outside the orphan count"
        );
        assert_eq!(count_orphan_typed_blobs(&db, 10).await.expect("orphans"), 0);
        assert_eq!(cursor_identity(&db).await, cursor_before);

        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_git_object (
                    stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                 ) VALUES ('{stream_id}', 'sha1', '{:040x}', 'commit', 1, decode('61', 'hex'))",
                1u32
            ),
        )
        .await;
        let visible_blob = format!("{:040x}", 2u32);
        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_git_object (
                    stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                 ) VALUES ('{stream_id}', 'sha1', '{visible_blob}', 'blob', 1, NULL)"
            ),
        )
        .await;
        insert_object(&db, &stream_id, "sha1", &visible_blob, true).await;
        assert_eq!(count_orphan_typed_blobs(&db, 10).await.expect("orphans"), 0);

        let hidden_blob = format!("{:040x}", 3u32);
        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_git_object (
                    stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                 ) VALUES ('{stream_id}', 'sha1', '{hidden_blob}', 'blob', 1, NULL)"
            ),
        )
        .await;
        insert_object(&db, &stream_id, "sha1", &hidden_blob, false).await;
        for n in 4u32..8 {
            exec_sql(
                &db,
                &format!(
                    "INSERT INTO trace_git_object (
                        stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes
                     ) VALUES ('{stream_id}', 'sha1', '{:040x}', 'blob', 1, NULL)",
                    n
                ),
            )
            .await;
        }
        assert_eq!(count_orphan_typed_blobs(&db, 2).await.expect("capped"), 3);
        assert_eq!(count_orphan_typed_blobs(&db, 100).await.expect("full"), 5);

        let page_bytes = 50_000_000;
        let mut guard = ImportPageGuard::new();
        let mut limits = open_import_limits(11, 30, i64::MAX);
        let missing = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            missing,
            ImportPageDecision::Stop(ImportPageStop::ProbeFailed)
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);

        exec_sql(
            &db,
            "INSERT INTO mega2_volume_reading (
                probe_id, free_bytes, used_bytes, sampled_at, volume_id
             ) VALUES (
                'data-probe', 100, 1, clock_timestamp() - interval '1 hour', 'data-probe'
             )",
        )
        .await;
        let stale = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(stale, ImportPageDecision::Stop(ImportPageStop::ProbeFailed));
        assert_eq!(cursor_identity(&db).await, cursor_before);

        exec_sql(
            &db,
            "INSERT INTO mega2_volume_reading (
                probe_id, free_bytes, used_bytes, sampled_at, volume_id
             ) VALUES (
                'data-probe', 10, 1, clock_timestamp(), 'data-probe'
             )",
        )
        .await;
        let low = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            low,
            ImportPageDecision::Stop(ImportPageStop::VolumeFree {
                free_bytes: 10,
                floor: 11,
            })
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);

        exec_sql(
            &db,
            "INSERT INTO mega2_volume_reading (
                probe_id, free_bytes, used_bytes, sampled_at, volume_id
             ) VALUES (
                'data-probe', 11, 1, clock_timestamp() + interval '2 seconds', 'data-probe'
             )",
        )
        .await;
        let resumed = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            resumed,
            ImportPageDecision::Continue { orphan_rows: 5 },
            "page bytes are not the WAL limit, and a missing object-store reading does not stop"
        );
        let ignored_zero = import_page(&mut guard, &db, &limits, page_bytes, Some(0)).await;
        assert_eq!(
            ignored_zero,
            ImportPageDecision::Continue { orphan_rows: 5 }
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);

        let delay = archive_delay_seconds(&db).await.expect("archive delay");
        limits.archive_delay_limit = delay - 1;
        let delayed = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert!(
            matches!(
                delayed,
                ImportPageDecision::Stop(ImportPageStop::ArchiveDelay {
                    delay_seconds,
                    limit,
                }) if limit == delay - 1 && delay_seconds >= delay && delay_seconds > limit
            ),
            "{delayed:?}"
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        limits.archive_delay_limit = delay.saturating_add(2);
        let archive_clear = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            archive_clear,
            ImportPageDecision::Continue { orphan_rows: 5 }
        );

        exec_sql(
            &db,
            "INSERT INTO mega2_volume_reading (
                probe_id, free_bytes, used_bytes, sampled_at, volume_id
             ) VALUES (
                'data-probe', 11, 1, clock_timestamp() + interval '3 seconds', 'other-volume'
             )",
        )
        .await;
        let wrong_volume = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            wrong_volume,
            ImportPageDecision::Stop(ImportPageStop::ProbeFailed)
        );
        exec_sql(
            &db,
            "INSERT INTO mega2_volume_reading (
                probe_id, free_bytes, used_bytes, sampled_at, volume_id
             ) VALUES (
                'data-probe', 11, 1, clock_timestamp() + interval '4 seconds', 'data-probe'
             )",
        )
        .await;
        limits.wal_increment_limit = 0;
        let wal_stop = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert!(
            matches!(
                wal_stop,
                ImportPageDecision::Stop(ImportPageStop::WalIncrement {
                    increment,
                    limit: 0,
                }) if increment > 0
            ),
            "WAL growth above the operator limit stops even though the page is larger: {wal_stop:?}"
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        limits.wal_increment_limit = i64::MAX;
        let wal_clear = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(wal_clear, ImportPageDecision::Continue { orphan_rows: 5 });

        limits.orphan_threshold = 2;
        let orphan_stop = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            orphan_stop,
            ImportPageDecision::Stop(ImportPageStop::OrphanRows {
                counted: 3,
                threshold: 2,
            })
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        limits.orphan_threshold = 5;
        let orphan_clear = import_page(&mut guard, &db, &limits, page_bytes, None).await;
        assert_eq!(
            orphan_clear,
            ImportPageDecision::Continue { orphan_rows: 5 }
        );
        assert_eq!(cursor_identity(&db).await, cursor_before);
        assert_eq!(reservation_count(&db).await, held_reservations);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_admission",
            )
            .await,
            0
        );
    }

    fn open_import_limits(floor: i64, max_age: i64, orphan: i64) -> ImportCapacityLimits {
        ImportCapacityLimits {
            wal_increment_limit: i64::MAX,
            archive_delay_limit: i64::MAX,
            data_probe_id: "data-probe".to_owned(),
            data_free_floor: floor,
            sample_max_age_seconds: max_age,
            orphan_threshold: orphan,
        }
    }

    async fn import_page(
        guard: &mut ImportPageGuard,
        db: &sea_orm::DatabaseConnection,
        limits: &ImportCapacityLimits,
        page_bytes: i64,
        object_free: Option<i64>,
    ) -> ImportPageDecision {
        crate::jupiter::service::trace_typed_migration_service::before_import_page(
            guard,
            db,
            limits,
            page_bytes,
            object_free,
        )
        .await
        .expect("import page gate")
    }

    async fn exec_sql(db: &sea_orm::DatabaseConnection, sql: &str) {
        db.execute_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .expect("exec");
    }

    async fn reserved_total(db: &sea_orm::DatabaseConnection) -> Option<i64> {
        db.query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT reserved_bytes AS v FROM trace_typed_admission",
        ))
        .await
        .expect("reserved")
        .expect("singleton")
        .try_get("", "v")
        .expect("reserved bytes")
    }

    #[tokio::test]
    async fn trace_typed_reservation_reconcile() {
        let (_temp, db) = database().await;
        assert_eq!(RESERVATION_RECONCILE_PAGE, 128);
        let publish = include_str!("../service/trace_publish_service.rs");
        let publish_prod = publish.split("#[cfg(test)]").next().unwrap();
        let reconcile_name = ["reconcile_expired", "_reservations"].concat();
        assert!(
            !publish_prod.contains(&reconcile_name),
            "publish must not call reconcile"
        );

        exec_sql(
            &db,
            "INSERT INTO trace_typed_admission (singleton) VALUES (true)",
        )
        .await;
        exec_sql(
            &db,
            "INSERT INTO mega2_admission_publish (
                reservation_id, status, stream_id, idempotency_key,
                commit_tree_raw_bytes, object_count, started
             ) VALUES ('done-1', 'finished', 'stream', 'key', 4, 1, true)",
        )
        .await;
        let publish_before = scalar_i64(
            &db,
            "SELECT count(*)::bigint AS v FROM mega2_admission_publish",
        )
        .await;

        let stream_id = Uuid::new_v4().to_string();
        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_typed_reservation (
                    stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
                 ) VALUES
                 ('{stream_id}', 'fresh', 'oid-a', clock_timestamp() + interval '1 hour', 'r-fresh', 4),
                 ('{stream_id}', 'old-a', 'oid-a', clock_timestamp() - interval '1 second', 'r-a', 3),
                 ('{stream_id}', 'old-b', 'oid-a', clock_timestamp() - interval '1 second', 'r-b', 11),
                 ('{stream_id}', 'kept', 'oid-a', clock_timestamp() + interval '1 hour', 'r-kept', 9)"
            ),
        )
        .await;
        exec_sql(
            &db,
            "UPDATE trace_typed_admission SET reserved_bytes = 27 WHERE singleton",
        )
        .await;
        insert_membership(&db, &stream_id, "sha1", "oid-a", true).await;

        let first = reconcile_expired_reservations(&db)
            .await
            .expect("first reconcile");
        assert_eq!(first.deleted_rows, 2);
        assert_eq!(first.released_bytes, 14);
        assert_eq!(first.reserved_total, 13);
        assert_eq!(reserved_total(&db).await, Some(13));
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation \
                 WHERE idempotency_key IN ('fresh', 'kept')",
            )
            .await,
            2,
            "unexpired rows stay, including another key for the same oid"
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation \
                 WHERE idempotency_key IN ('old-a', 'old-b')",
            )
            .await,
            0
        );
        let again = reconcile_expired_reservations(&db)
            .await
            .expect("second reconcile");
        assert_eq!(again.deleted_rows, 0);
        assert_eq!(again.released_bytes, 0);
        assert_eq!(again.reserved_total, 13);
        assert_eq!(reserved_total(&db).await, Some(13));

        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_typed_reservation (
                    stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
                 ) VALUES
                 ('{stream_id}', 'held', 'oid-b', clock_timestamp() - interval '1 second', 'r-held', 5),
                 ('{stream_id}', 'free', 'oid-c', clock_timestamp() - interval '1 second', 'r-free', 6)"
            ),
        )
        .await;
        exec_sql(
            &db,
            "UPDATE trace_typed_admission SET reserved_bytes = 24 WHERE singleton",
        )
        .await;
        let pool = db.get_postgres_connection_pool().clone();
        let mut holder = pool.acquire().await.expect("holder");
        let schema: String = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT current_schema() AS v",
            ))
            .await
            .expect("schema")
            .expect("schema row")
            .try_get("", "v")
            .expect("schema name");
        sqlx::raw_sql(sqlx::AssertSqlSafe(format!(
            "SET search_path TO \"{schema}\", public"
        )))
        .execute(&mut *holder)
        .await
        .expect("holder search path");
        sqlx::raw_sql(sqlx::AssertSqlSafe("BEGIN".to_owned()))
            .execute(&mut *holder)
            .await
            .expect("holder begin");
        sqlx::raw_sql(sqlx::AssertSqlSafe(
            "SELECT counted_bytes FROM trace_typed_reservation WHERE idempotency_key = 'held' FOR UPDATE"
                .to_owned(),
        ))
        .execute(&mut *holder)
        .await
        .expect("hold reservation");
        let skipped = reconcile_expired_reservations(&db)
            .await
            .expect("skip locked reservation");
        assert_eq!(skipped.deleted_rows, 1);
        assert_eq!(skipped.released_bytes, 6);
        assert_eq!(skipped.reserved_total, 18);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation \
                 WHERE idempotency_key = 'held'",
            )
            .await,
            1
        );
        sqlx::raw_sql(sqlx::AssertSqlSafe("COMMIT".to_owned()))
            .execute(&mut *holder)
            .await
            .expect("release held row");
        let after_release = reconcile_expired_reservations(&db)
            .await
            .expect("delete the row that was held");
        assert_eq!(after_release.deleted_rows, 1);
        assert_eq!(after_release.released_bytes, 5);
        assert_eq!(after_release.reserved_total, 13);

        exec_sql(
            &db,
            &format!(
                "INSERT INTO trace_typed_reservation (
                    stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
                 ) VALUES (
                    '{stream_id}', 'order', 'oid-d', clock_timestamp() - interval '1 second', 'r-order', 1
                 )"
            ),
        )
        .await;
        sqlx::raw_sql(sqlx::AssertSqlSafe("BEGIN".to_owned()))
            .execute(&mut *holder)
            .await
            .expect("order begin");
        sqlx::raw_sql(sqlx::AssertSqlSafe(
            "SELECT reserved_bytes FROM trace_typed_admission WHERE singleton FOR UPDATE"
                .to_owned(),
        ))
        .execute(&mut *holder)
        .await
        .expect("hold singleton");
        let holder_pid: i32 = sqlx::query_scalar("SELECT pg_catalog.pg_backend_pid()")
            .fetch_one(&mut *holder)
            .await
            .expect("holder pid");
        let worker = db.clone();
        let waiting = tokio::spawn(async move { reconcile_expired_reservations(&worker).await });
        let mut saw_wait = false;
        let waiter_sql = format!(
            "SELECT count(*)::bigint AS v
             FROM pg_locks waiting
             WHERE waiting.locktype = 'transactionid'
               AND NOT waiting.granted
               AND waiting.transactionid = (
                   SELECT holder.transactionid
                   FROM pg_locks holder
                   WHERE holder.locktype = 'transactionid'
                     AND holder.granted
                     AND holder.pid = {holder_pid}
                   LIMIT 1
               )
               AND NOT EXISTS (
                   SELECT 1
                   FROM pg_locks held
                   JOIN pg_class reservation ON reservation.oid = held.relation
                   JOIN pg_namespace n ON n.oid = reservation.relnamespace
                   WHERE held.pid = waiting.pid
                     AND held.granted
                     AND n.nspname = current_schema()
                     AND reservation.relname = 'trace_typed_reservation'
               )"
        );
        for _ in 0..80 {
            let waiters = scalar_i64(&db, &waiter_sql).await;
            if waiters >= 1 {
                saw_wait = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(
            saw_wait,
            "reconcile did not wait on the singleton before locking a reservation"
        );
        sqlx::raw_sql(sqlx::AssertSqlSafe("COMMIT".to_owned()))
            .execute(&mut *holder)
            .await
            .expect("release singleton");
        let ordered = waiting.await.expect("join reconcile").expect("ordered");
        assert_eq!(ordered.deleted_rows, 1);
        assert_eq!(ordered.released_bytes, 1);
        assert_eq!(ordered.reserved_total, 12);

        exec_sql(&db, "DELETE FROM trace_typed_reservation").await;
        exec_sql(
            &db,
            "UPDATE trace_typed_admission SET reserved_bytes = 20 WHERE singleton",
        )
        .await;
        let absent = reconcile_expired_reservations(&db)
            .await
            .expect("no row to delete");
        assert_eq!(absent.deleted_rows, 0);
        assert_eq!(absent.released_bytes, 0);
        assert_eq!(absent.reserved_total, 20);
        assert_eq!(reserved_total(&db).await, Some(20));

        exec_sql(
            &db,
            "UPDATE trace_typed_admission SET reserved_bytes = 129 WHERE singleton",
        )
        .await;
        exec_sql(
            &db,
            "INSERT INTO trace_typed_reservation (
                stream_id, idempotency_key, oid, expires_at, reservation_id, counted_bytes
             )
             SELECT 'page', 'k' || g::text, 'oid-page',
                    clock_timestamp() - interval '1 second',
                    'page-' || g::text, 1
             FROM generate_series(1, 129) AS g",
        )
        .await;
        let page = reconcile_expired_reservations(&db)
            .await
            .expect("first page");
        assert_eq!(page.deleted_rows, RESERVATION_RECONCILE_PAGE);
        assert_eq!(page.released_bytes, RESERVATION_RECONCILE_PAGE);
        assert_eq!(page.reserved_total, 1);
        assert_eq!(reservation_count(&db).await, 1);
        let tail = reconcile_expired_reservations(&db).await.expect("last row");
        assert_eq!(tail.deleted_rows, 1);
        assert_eq!(tail.released_bytes, 1);
        assert_eq!(tail.reserved_total, 0);
        let done = reconcile_expired_reservations(&db)
            .await
            .expect("nothing left");
        assert_eq!(done.deleted_rows, 0);
        assert_eq!(done.reserved_total, 0);

        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_git_object").await,
            0
        );
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT count(*)::bigint AS v FROM mega2_admission_publish \
                 WHERE reservation_id = 'done-1' AND status = 'finished'",
            )
            .await,
            publish_before
        );
    }

    async fn begin_publish_prewrite(permits: &TypedWritePermits) -> TypedPublishPermit {
        permits
            .acquire_publish(Instant::now() + Duration::from_secs(2))
            .await
            .expect("prewrite permit")
    }
}
