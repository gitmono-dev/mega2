//! Service entry for raw traces objects. Key derivation and byte preservation
//! stay in `trace_object_storage`.

use std::future::Future;

use crate::{
    ceres::traces::admission::IngestContinuation,
    common::errors::{MegaError, TracesError},
    config::TracesProtocolLimits,
    jupiter::storage::{object_storage::MegaObjectStorageWrapper, trace_object_storage},
};

/// Push retains its original deadline; fetch supplies request cancellation only.
pub(crate) trait RawReadControl: Sync {
    fn check(&self) -> Result<(), MegaError>;

    fn checkpoint(&self) -> impl Future<Output = Result<(), MegaError>> + Send;

    fn run<T: Send>(
        &self,
        future: impl Future<Output = Result<T, MegaError>> + Send,
    ) -> impl Future<Output = Result<T, MegaError>> + Send;
}

impl RawReadControl for IngestContinuation {
    fn check(&self) -> Result<(), MegaError> {
        IngestContinuation::check(self)
    }

    async fn checkpoint(&self) -> Result<(), MegaError> {
        IngestContinuation::checkpoint(self).await
    }

    async fn run<T: Send>(
        &self,
        future: impl Future<Output = Result<T, MegaError>> + Send,
    ) -> Result<T, MegaError> {
        IngestContinuation::run(self, future).await
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RawObjectType {
    Commit,
    Tree,
    Blob,
    Tag,
}

impl RawObjectType {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Commit => "commit",
            Self::Tree => "tree",
            Self::Blob => "blob",
            Self::Tag => "tag",
        }
    }
}

pub(crate) struct VerifiedRawObject {
    object_type: RawObjectType,
    bytes: Vec<u8>,
}

impl VerifiedRawObject {
    pub(crate) fn object_type(&self) -> RawObjectType {
        self.object_type
    }

    pub(crate) fn bytes(&self) -> &[u8] {
        &self.bytes
    }

    pub(crate) fn into_bytes(self) -> Vec<u8> {
        self.bytes
    }
}

async fn hash_payload<D: sha2::Digest + Default>(
    object_type: RawObjectType,
    payload: &[u8],
    control: &impl RawReadControl,
) -> Result<String, MegaError> {
    let mut hash = D::new();
    hash.update(format!("{} {}\0", object_type.as_str(), payload.len()).as_bytes());
    for chunk in payload.chunks(64 * 1024) {
        control.checkpoint().await?;
        hash.update(chunk);
    }
    control.check()?;
    Ok(hex::encode(hash.finalize()))
}

pub(crate) async fn raw_object_oid(
    hash_kind: &str,
    object_type: RawObjectType,
    payload: &[u8],
    control: &impl RawReadControl,
) -> Result<String, MegaError> {
    if payload.len() as u64 > TracesProtocolLimits::MAX_OBJECT_BYTES {
        return Err(MegaError::Traces(TracesError::ResponseBudget));
    }
    match hash_kind {
        "sha1" => hash_payload::<sha1::Sha1>(object_type, payload, control).await,
        "sha256" => hash_payload::<sha2::Sha256>(object_type, payload, control).await,
        _ => Err(MegaError::Traces(TracesError::InvalidParameter)),
    }
}

pub(crate) async fn verify_raw_object(
    hash_kind: &str,
    oid: &str,
    bytes: Vec<u8>,
    control: &impl RawReadControl,
) -> Result<VerifiedRawObject, MegaError> {
    let width = match hash_kind {
        "sha1" => 40,
        "sha256" => 64,
        _ => return Err(MegaError::Traces(TracesError::InvalidParameter)),
    };
    if oid.len() != width || !oid.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(MegaError::Traces(TracesError::ObjectIntegrity));
    }
    let mut matching = None;
    for object_type in [
        RawObjectType::Commit,
        RawObjectType::Tree,
        RawObjectType::Blob,
        RawObjectType::Tag,
    ] {
        let actual = raw_object_oid(hash_kind, object_type, &bytes, control).await?;
        if actual.eq_ignore_ascii_case(oid) && matching.replace(object_type).is_some() {
            return Err(MegaError::Traces(TracesError::ObjectIntegrity));
        }
    }
    Ok(VerifiedRawObject {
        object_type: matching.ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?,
        bytes,
    })
}

pub(crate) fn raw_storage_error(error: MegaError) -> MegaError {
    match error.map_storage_state_conflict() {
        error @ MegaError::Traces(_) => error,
        // A conditional-create visibility race and backend IO both fail closed.
        // The activation-fence SQLSTATE is already StorageStateConflict above.
        _ => MegaError::Traces(TracesError::QueryTimeout),
    }
}

/// Reads and writes raw Git bytes for one stream.
///
/// `new` keeps the object store only. An active typed read needs `with_db`.
#[derive(Clone)]
pub struct TraceObjectService {
    store: MegaObjectStorageWrapper,
    db: Option<sea_orm::DatabaseConnection>,
}

impl TraceObjectService {
    pub fn new(store: MegaObjectStorageWrapper) -> Self {
        Self { store, db: None }
    }

    /// Production fetch and publication carry the request database connection.
    pub fn with_db(db: sea_orm::DatabaseConnection, store: MegaObjectStorageWrapper) -> Self {
        Self {
            store,
            db: Some(db),
        }
    }

    pub(crate) fn connection(&self) -> Option<&sea_orm::DatabaseConnection> {
        self.db.as_ref()
    }

    pub fn mock() -> Self {
        Self::new(crate::jupiter::storage::object_storage::mock_object_storage())
    }

    pub async fn put_raw(
        &self,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        bytes: &[u8],
    ) -> Result<(), MegaError> {
        trace_object_storage::put_raw(&self.store, stream_id, hash_kind, oid, bytes).await
    }

    /// Writes one typed commit, tree, or blob witness. Publish does not call this.
    /// `raw` is the payload without a Git header. `deadline` bounds the conflict recheck.
    pub(crate) async fn write_typed_object<C>(
        &self,
        db: &C,
        stream_id: &str,
        hash_kind: &str,
        object_type: &str,
        raw: &[u8],
        deadline: std::time::Instant,
    ) -> Result<crate::callisto::trace_git_object::Model, MegaError>
    where
        C: sea_orm::ConnectionTrait,
    {
        crate::jupiter::storage::trace_typed_storage::write_typed_object(
            db,
            Some(&self.store),
            crate::jupiter::storage::trace_typed_storage::TypedObjectWrite {
                stream_id,
                hash_kind,
                object_type,
                raw,
            },
            deadline,
        )
        .await
    }

    pub async fn get_raw(
        &self,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
    ) -> Result<Option<Vec<u8>>, MegaError> {
        trace_object_storage::get_raw(&self.store, stream_id, hash_kind, oid).await
    }

    pub async fn read_delta_base<C>(
        &self,
        db: &C,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
    ) -> Result<Option<Vec<u8>>, MegaError>
    where
        C: sea_orm::ConnectionTrait,
    {
        read_delta_base_unified(db, &self.store, stream_id, hash_kind, oid).await
    }

    /// One visible member for fetch. Legacy bytes still come from this stream's
    /// object key; active bytes come from the typed row. The Git id is checked.
    pub(crate) async fn read_fetch_member<C>(
        &self,
        db: &C,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        control: &impl RawReadControl,
    ) -> Result<VerifiedRawObject, MegaError>
    where
        C: sea_orm::ConnectionTrait,
    {
        let bytes = read_objects(
            db,
            &self.store,
            &[ObjectRead {
                stream_id,
                hash_kind,
                oid,
            }],
            ReadAudience::Public,
            MissingObject::Reject,
            std::time::Instant::now() + std::time::Duration::from_secs(3600),
            crate::jupiter::storage::trace_typed_storage::instance_read_permits(),
            control,
        )
        .await?
        .into_iter()
        .next()
        .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
        verify_raw_object(hash_kind, oid, bytes, control).await
    }

    /// Verifies identity only; the caller must independently qualify stream membership.
    pub(crate) async fn read_verified_raw(
        &self,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        control: &impl RawReadControl,
    ) -> Result<Option<VerifiedRawObject>, MegaError> {
        use futures::StreamExt;

        let key = trace_object_storage::object_key(stream_id, hash_kind, oid)?;
        let bytes = control
            .run(async {
                let (mut stream, meta) = match self.store.inner.get_stream(&key).await {
                    Ok(value) => value,
                    Err(error) if error.is_not_found() => return Ok(None),
                    Err(error) => return Err(raw_storage_error(error.into())),
                };
                let size = u64::try_from(meta.size)
                    .map_err(|_| MegaError::Traces(TracesError::ObjectIntegrity))?;
                if size > TracesProtocolLimits::MAX_OBJECT_BYTES {
                    return Err(MegaError::Traces(TracesError::ResponseBudget));
                }
                let mut bytes = Vec::new();
                while let Some(chunk) = stream.next().await {
                    control.checkpoint().await?;
                    let chunk = chunk.map_err(|error| raw_storage_error(error.into()))?;
                    let total = bytes
                        .len()
                        .checked_add(chunk.len())
                        .ok_or(MegaError::Traces(TracesError::ResponseBudget))?;
                    if total as u64 > TracesProtocolLimits::MAX_OBJECT_BYTES {
                        return Err(MegaError::Traces(TracesError::ResponseBudget));
                    }
                    bytes
                        .try_reserve_exact(chunk.len())
                        .map_err(|_| MegaError::Traces(TracesError::ResponseBudget))?;
                    bytes.extend_from_slice(&chunk);
                }
                if bytes.len() as u64 != size {
                    return Err(MegaError::Traces(TracesError::ObjectIntegrity));
                }
                Ok(Some(bytes))
            })
            .await?;
        match bytes {
            Some(bytes) => verify_raw_object(hash_kind, oid, bytes, control)
                .await
                .map(Some),
            None => Ok(None),
        }
    }
}

#[derive(Clone, Copy)]
pub(crate) struct ObjectRead<'a> {
    pub stream_id: &'a str,
    pub hash_kind: &'a str,
    pub oid: &'a str,
}

#[derive(Clone, Copy)]
pub(crate) enum ReadAudience<'a> {
    Public,
    PublishPrivate { sealed: &'a [&'a str] },
}

#[derive(Clone, Copy)]
pub(crate) enum MissingObject {
    /// A missing legacy key is not a delta base.
    Absent,
    /// A public or fetch read of a missing body fails closed.
    Reject,
}

enum Loaded {
    Bytes(Vec<u8>),
    Absent,
}

pub(crate) struct IdleControl;

impl RawReadControl for IdleControl {
    fn check(&self) -> Result<(), MegaError> {
        Ok(())
    }

    async fn checkpoint(&self) -> Result<(), MegaError> {
        Ok(())
    }

    async fn run<T: Send>(
        &self,
        future: impl Future<Output = Result<T, MegaError>> + Send,
    ) -> Result<T, MegaError> {
        future.await
    }
}

async fn read_delta_base_unified<C>(
    db: &C,
    store: &MegaObjectStorageWrapper,
    stream_id: &str,
    hash_kind: &str,
    oid: &str,
) -> Result<Option<Vec<u8>>, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    let loaded = read_objects(
        db,
        store,
        &[ObjectRead {
            stream_id,
            hash_kind,
            oid,
        }],
        ReadAudience::Public,
        MissingObject::Absent,
        std::time::Instant::now() + std::time::Duration::from_secs(60),
        crate::jupiter::storage::trace_typed_storage::instance_read_permits(),
        &IdleControl,
    )
    .await?;
    Ok(loaded.into_iter().next())
}

#[allow(clippy::too_many_arguments)] // audience, missing policy, deadline, and the permit pool stay explicit
pub(crate) async fn read_objects<C, R>(
    db: &C,
    store: &MegaObjectStorageWrapper,
    reads: &[ObjectRead<'_>],
    audience: ReadAudience<'_>,
    missing: MissingObject,
    deadline: std::time::Instant,
    permits: &crate::jupiter::storage::trace_typed_storage::TypedReadPermits,
    control: &R,
) -> Result<Vec<Vec<u8>>, MegaError>
where
    C: sea_orm::ConnectionTrait,
    R: RawReadControl,
{
    use crate::jupiter::storage::{
        trace_storage_state_storage::{
            STORAGE_STATE_ACTIVE, STORAGE_STATE_IMPORTING, STORAGE_STATE_LEGACY,
            STORAGE_STATE_READY,
        },
        trace_typed_storage::{
            TYPED_WRITE_BATCH_MAX_BYTES, TYPED_WRITE_BATCH_MAX_OBJECTS, TypedBatchObject,
            split_typed_read_batches,
        },
    };

    if std::time::Instant::now() >= deadline {
        return Err(MegaError::Traces(TracesError::QueryTimeout));
    }
    let state = control.run(storage_state_text(db)).await?;
    let active = match state.as_str() {
        STORAGE_STATE_LEGACY | STORAGE_STATE_IMPORTING | STORAGE_STATE_READY => false,
        STORAGE_STATE_ACTIVE => true,
        _ => return Err(MegaError::Traces(TracesError::ObjectIntegrity)),
    };
    let mut accepted = Vec::with_capacity(reads.len());
    for read in reads {
        if control.run(member_accepted(db, read, audience)).await? {
            accepted.push(*read);
        } else {
            match missing {
                MissingObject::Absent => {}
                MissingObject::Reject => {
                    return Err(MegaError::Traces(TracesError::ObjectIntegrity));
                }
            }
        }
    }
    let reads = accepted;
    let mut sizes = Vec::with_capacity(reads.len());
    for read in &reads {
        let typed = control.run(typed_size(db, read)).await?;
        let raw_bytes = match typed {
            Some(size) => size,
            None if active => return Err(MegaError::Traces(TracesError::ObjectIntegrity)),
            // An object key's length is known only while that object is read.
            // Planning it as a full batch keeps it inside the 16MiB limit.
            None => TYPED_WRITE_BATCH_MAX_BYTES,
        };
        sizes.push(TypedBatchObject { raw_bytes });
    }
    let ranges = split_typed_read_batches(&sizes)?;
    let mut loaded = Vec::with_capacity(reads.len());
    for range in ranges {
        if range.len() > TYPED_WRITE_BATCH_MAX_OBJECTS {
            return Err(MegaError::Traces(TracesError::InvalidParameter));
        }
        let batch = permits
            .with_read_permit(deadline, || async {
                control.checkpoint().await?;
                let mut batch = Vec::with_capacity(range.len());
                let mut total = 0u64;
                for read in &reads[range] {
                    if std::time::Instant::now() >= deadline {
                        return Err(MegaError::Traces(TracesError::QueryTimeout));
                    }
                    let bytes = match control
                        .run(load_member(db, store, read, audience, active))
                        .await?
                    {
                        Loaded::Absent => match missing {
                            MissingObject::Absent => continue,
                            MissingObject::Reject => {
                                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
                            }
                        },
                        Loaded::Bytes(bytes) => bytes,
                    };
                    let len = u64::try_from(bytes.len())
                        .map_err(|_| MegaError::Traces(TracesError::ResponseBudget))?;
                    if len > TracesProtocolLimits::MAX_OBJECT_BYTES {
                        return Err(MegaError::Traces(TracesError::ResponseBudget));
                    }
                    if !batch.is_empty()
                        && (len > TYPED_WRITE_BATCH_MAX_BYTES
                            || total.saturating_add(len) > TYPED_WRITE_BATCH_MAX_BYTES)
                    {
                        return Err(MegaError::Traces(TracesError::InvalidParameter));
                    }
                    total = total.saturating_add(len);
                    batch.push(bytes);
                }
                Ok(batch)
            })
            .await?;
        loaded.extend(batch);
    }
    Ok(loaded)
}

async fn storage_state_text<C>(db: &C) -> Result<String, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    let row = db
        .query_one_raw(sea_orm::Statement::from_string(
            sea_orm::DatabaseBackend::Postgres,
            "SELECT state AS v FROM trace_storage_state".to_owned(),
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
    row.try_get("", "v")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))
}

async fn typed_size<C>(db: &C, read: &ObjectRead<'_>) -> Result<Option<u64>, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    let row = db
        .query_one_raw(sea_orm::Statement::from_sql_and_values(
            sea_orm::DatabaseBackend::Postgres,
            "SELECT size_bytes FROM trace_git_object \
             WHERE stream_id COLLATE \"C\" = $1 COLLATE \"C\" \
               AND hash_kind COLLATE \"C\" = $2 COLLATE \"C\" \
               AND oid COLLATE \"C\" = $3 COLLATE \"C\"",
            [
                read.stream_id.into(),
                read.hash_kind.into(),
                read.oid.into(),
            ],
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let Some(row) = row else {
        return Ok(None);
    };
    let size: i64 = row
        .try_get("", "size_bytes")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    u64::try_from(size)
        .map(Some)
        .map_err(|_| MegaError::Traces(TracesError::ObjectIntegrity))
}

async fn load_member<C>(
    db: &C,
    store: &MegaObjectStorageWrapper,
    read: &ObjectRead<'_>,
    audience: ReadAudience<'_>,
    active: bool,
) -> Result<Loaded, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    if !member_accepted(db, read, audience).await? {
        return Ok(Loaded::Absent);
    }
    if active {
        load_active(db, store, read).await
    } else {
        match trace_object_storage::get_raw(store, read.stream_id, read.hash_kind, read.oid).await?
        {
            Some(bytes) => Ok(Loaded::Bytes(bytes)),
            None => Ok(Loaded::Absent),
        }
    }
}

async fn member_accepted<C>(
    db: &C,
    read: &ObjectRead<'_>,
    audience: ReadAudience<'_>,
) -> Result<bool, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    if let ReadAudience::PublishPrivate { sealed } = audience
        && sealed.iter().any(|oid| oid.eq_ignore_ascii_case(read.oid))
    {
        return Ok(true);
    }
    let row = db
        .query_one_raw(sea_orm::Statement::from_sql_and_values(
            sea_orm::DatabaseBackend::Postgres,
            "SELECT visible FROM trace_object \
             WHERE stream_id COLLATE \"C\" = $1 COLLATE \"C\" \
               AND hash_kind COLLATE \"C\" = $2 COLLATE \"C\" \
               AND oid COLLATE \"C\" = $3 COLLATE \"C\"",
            [
                read.stream_id.into(),
                read.hash_kind.into(),
                read.oid.into(),
            ],
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let Some(row) = row else {
        return Ok(false);
    };
    let visible: bool = row
        .try_get("", "visible")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    Ok(visible)
}

async fn load_active<C>(
    db: &C,
    store: &MegaObjectStorageWrapper,
    read: &ObjectRead<'_>,
) -> Result<Loaded, MegaError>
where
    C: sea_orm::ConnectionTrait,
{
    let row = db
        .query_one_raw(sea_orm::Statement::from_sql_and_values(
            sea_orm::DatabaseBackend::Postgres,
            "SELECT object_type, size_bytes, raw_bytes FROM trace_git_object \
             WHERE stream_id COLLATE \"C\" = $1 COLLATE \"C\" \
               AND hash_kind COLLATE \"C\" = $2 COLLATE \"C\" \
               AND oid COLLATE \"C\" = $3 COLLATE \"C\"",
            [
                read.stream_id.into(),
                read.hash_kind.into(),
                read.oid.into(),
            ],
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
    let object_type: String = row
        .try_get("", "object_type")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let size: i64 = row
        .try_get("", "size_bytes")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let raw: Option<Vec<u8>> = row
        .try_get("", "raw_bytes")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    let size = u64::try_from(size).map_err(|_| MegaError::Traces(TracesError::ObjectIntegrity))?;
    match object_type.as_str() {
        "commit" | "tree" => {
            let bytes = raw.ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
            if bytes.len() as u64 != size {
                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
            }
            let kind = if object_type == "commit" {
                RawObjectType::Commit
            } else {
                RawObjectType::Tree
            };
            let actual = raw_object_oid(read.hash_kind, kind, &bytes, &IdleControl).await?;
            if !actual.eq_ignore_ascii_case(read.oid) {
                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
            }
            Ok(Loaded::Bytes(bytes))
        }
        "blob" => {
            if raw.is_some() {
                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
            }
            let bytes =
                trace_object_storage::get_raw(store, read.stream_id, read.hash_kind, read.oid)
                    .await?
                    .ok_or(MegaError::Traces(TracesError::ObjectIntegrity))?;
            if bytes.len() as u64 != size {
                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
            }
            let actual =
                raw_object_oid(read.hash_kind, RawObjectType::Blob, &bytes, &IdleControl).await?;
            if !actual.eq_ignore_ascii_case(read.oid) {
                return Err(MegaError::Traces(TracesError::ObjectIntegrity));
            }
            Ok(Loaded::Bytes(bytes))
        }
        _ => Err(MegaError::Traces(TracesError::ObjectIntegrity)),
    }
}

#[cfg(test)]
mod tests {
    use futures::StreamExt;
    use sea_orm::{ConnectionTrait, EntityTrait, PaginatorTrait};

    use super::{IdleControl, MissingObject, RawReadControl, *};
    use crate::{
        callisto::{trace_object, trace_stream},
        jupiter::{
            migration::apply_migrations,
            storage::{object_storage::mock_object_storage, trace_object_storage::object_key},
            tests::test_db_connection,
            utils::into_obj_stream::IntoObjectStream,
        },
        orbit_api::object_storage::{ObjectKey, ObjectMeta, ObjectNamespace},
    };

    #[tokio::test]
    async fn verified_raw_type_real_git_four_types_both_hashes_and_corruption() {
        use git_internal::hash::HashKind;

        use crate::ceres::traces::publication::tests::{Fixture, local_store};
        let (_directory, store) = local_store().await;
        let service = TraceObjectService::new(store);
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let mut fixture = Fixture::new(kind);
            fixture.object("blob", b"raw\x00\xffbytes");
            let tree = fixture.tree(&[]);
            let commit = fixture.commit(&tree, None);
            fixture.object("tag", format!("object {commit}\ntype commit\ntag sample\ntagger Test <test@example.test> 0 +0000\n\nraw tag\n").as_bytes());
            let decoded = fixture.decoded(None).await;
            let control = decoded.continuation();
            let stream = uuid::Uuid::new_v4().to_string();
            for (oid, kind, bytes) in &fixture.objects {
                let verified = verify_raw_object(fixture.hash_kind(), oid, bytes.clone(), control)
                    .await
                    .unwrap();
                assert_eq!(verified.object_type().as_str(), kind);
                assert_eq!(verified.bytes(), bytes);
                service
                    .put_raw(&stream, fixture.hash_kind(), oid, bytes)
                    .await
                    .unwrap();
                let read = service
                    .read_verified_raw(&stream, fixture.hash_kind(), oid, control)
                    .await
                    .unwrap()
                    .unwrap();
                assert_eq!(read.object_type(), verified.object_type());
                assert_eq!(read.bytes(), bytes);
                let mut corrupted = bytes.clone();
                corrupted.push(0);
                assert!(matches!(
                    verify_raw_object(fixture.hash_kind(), oid, corrupted, control).await,
                    Err(MegaError::Traces(TracesError::ObjectIntegrity))
                ));
                assert!(matches!(
                    verify_raw_object(
                        fixture.hash_kind(),
                        &"0".repeat(oid.len()),
                        bytes.clone(),
                        control
                    )
                    .await,
                    Err(MegaError::Traces(TracesError::ObjectIntegrity))
                ));
            }
        }
    }

    #[test]
    fn verified_raw_type_would_block_is_static_existing_error() {
        let error = raw_storage_error(
            std::io::Error::new(std::io::ErrorKind::WouldBlock, "private-object-key").into(),
        );
        assert!(matches!(
            error,
            MegaError::Traces(TracesError::QueryTimeout)
        ));
        assert!(!error.to_string().contains("private-object-key"));
    }

    const STREAM_A: &str = "11111111-1111-4111-8111-111111111111";
    const STREAM_B: &str = "22222222-2222-4222-8222-222222222222";
    const OID_SHA1: &str = "abcdef0123456789abcdef0123456789abcdef01";
    const OID_TREE: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    const OID_BLOB: &str = "cccccccccccccccccccccccccccccccccccccccc";
    const OID_TAG: &str = "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd";

    async fn open_db() -> (tempfile::TempDir, sea_orm::DatabaseConnection) {
        let dir = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(dir.path()).await;
        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");
        (dir, db)
    }

    async fn assert_no_membership(db: &sea_orm::DatabaseConnection) {
        assert_eq!(
            trace_stream::Entity::find()
                .count(db)
                .await
                .expect("stream count"),
            0
        );
        assert_eq!(
            trace_object::Entity::find()
                .count(db)
                .await
                .expect("object count"),
            0
        );
    }

    fn commit_payload() -> Vec<u8> {
        let mut bytes = Vec::new();
        bytes.extend_from_slice(b"tree 341e54913a3a43069f2927cc0f703e5a9f730df1\n");
        bytes.extend_from_slice(b"parent 1111111111111111111111111111111111111111\n");
        bytes.extend_from_slice(b"unknown-header kept\n");
        bytes.extend_from_slice(b"author Synthetic <synthetic@example.test> 0 +0000\n");
        bytes.extend_from_slice(b"committer Synthetic <synthetic@example.test> 0 +0000\n");
        bytes.extend_from_slice(
            b"gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\nmessage ",
        );
        bytes.push(0xff);
        bytes.push(b'\n');
        bytes
    }

    fn tree_payload() -> Vec<u8> {
        let mut bytes = b"100644 file".to_vec();
        bytes.push(0xff);
        bytes.push(0);
        bytes.extend_from_slice(&[0x22; 20]);
        bytes
    }

    fn blob_payload() -> Vec<u8> {
        let mut bytes = b"blob".to_vec();
        bytes.push(0xff);
        bytes
    }

    fn tag_payload() -> Vec<u8> {
        let mut bytes = b"object 341e54913a3a43069f2927cc0f703e5a9f730df1\ntype commit\ntag v1\nunknown-header kept\ntagger Synthetic <synthetic@example.test> 0 +0000\n\n".to_vec();
        bytes.push(0xff);
        bytes
    }

    #[tokio::test]
    async fn raw_roundtrip_preserves_commit_unknown_header_gpgsig_and_non_utf8() {
        let (_dir, db) = open_db().await;
        let service = TraceObjectService::mock();
        let commit = commit_payload();
        use git_internal::{
            hash::{HashKind, ObjectHash},
            internal::object::{ObjectTrait, commit::Commit},
        };
        let hash = ObjectHash::from_hex_for_kind(HashKind::Sha1, OID_SHA1).expect("oid");
        assert!(Commit::from_bytes(&commit, hash).is_err());
        service
            .put_raw(STREAM_A, "sha1", OID_SHA1, &commit)
            .await
            .expect("put");
        let stored = service
            .get_raw(STREAM_A, "sha1", OID_SHA1)
            .await
            .expect("get")
            .expect("present");
        assert_eq!(stored, commit);
        assert!(
            stored
                .windows(b"unknown-header".len())
                .any(|w| w == b"unknown-header")
        );
        assert!(stored.windows(b"gpgsig".len()).any(|w| w == b"gpgsig"));
        assert!(stored.contains(&0xff));
        service
            .put_raw(STREAM_A, "sha1", OID_SHA1, &commit)
            .await
            .expect("replay");
        let err = service
            .put_raw(STREAM_A, "sha1", OID_SHA1, b"replaced")
            .await
            .expect_err("conflict");
        assert!(err.to_string().contains("object_integrity"), "{err}");
        assert_eq!(
            service
                .get_raw(STREAM_A, "sha1", OID_SHA1)
                .await
                .expect("kept"),
            Some(commit)
        );
        assert_no_membership(&db).await;
    }

    #[tokio::test]
    async fn raw_roundtrip_preserves_tree_blob_and_tag() {
        let (_dir, db) = open_db().await;
        let service = TraceObjectService::mock();
        service
            .put_raw(STREAM_A, "sha1", OID_TREE, &tree_payload())
            .await
            .expect("tree");
        service
            .put_raw(STREAM_A, "sha1", OID_BLOB, &blob_payload())
            .await
            .expect("blob");
        service
            .put_raw(STREAM_A, "sha256", OID_TAG, &tag_payload())
            .await
            .expect("tag");
        assert_eq!(
            service
                .get_raw(STREAM_A, "sha1", OID_TREE)
                .await
                .expect("tree read"),
            Some(tree_payload())
        );
        assert_eq!(
            service
                .get_raw(STREAM_A, "sha1", OID_BLOB)
                .await
                .expect("blob read"),
            Some(blob_payload())
        );
        assert_eq!(
            service
                .get_raw(STREAM_A, "sha256", OID_TAG)
                .await
                .expect("tag read"),
            Some(tag_payload())
        );
        assert_no_membership(&db).await;
    }

    #[tokio::test]
    async fn raw_roundtrip_delta_base_stays_in_stream() {
        let (_dir, db) = open_db().await;
        let store = mock_object_storage();
        let service = TraceObjectService::new(store.clone());
        let own = commit_payload();
        let other = b"other-stream-bytes".to_vec();
        let git_bytes = b"git-namespace-bytes".to_vec();
        let traces_key = object_key(STREAM_A, "sha1", OID_SHA1).expect("key");
        store
            .inner
            .put_stream(
                &ObjectKey {
                    namespace: ObjectNamespace::Git,
                    key: OID_SHA1.to_owned(),
                },
                git_bytes.clone().into_stream(),
                ObjectMeta {
                    size: git_bytes.len() as i64,
                    ..Default::default()
                },
            )
            .await
            .expect("git plant");
        store
            .inner
            .put_stream(
                &ObjectKey {
                    namespace: ObjectNamespace::Log,
                    key: traces_key.key,
                },
                b"log-namespace-bytes".to_vec().into_stream(),
                ObjectMeta::default(),
            )
            .await
            .expect("log plant");
        service
            .put_raw(STREAM_B, "sha1", OID_SHA1, &other)
            .await
            .expect("other");
        assert_eq!(
            service
                .read_delta_base(&db, STREAM_A, "sha1", OID_SHA1)
                .await
                .expect("absent"),
            None
        );
        service
            .put_raw(STREAM_A, "sha1", OID_SHA1, &own)
            .await
            .expect("own");
        insert_stream(&db, STREAM_A, "sha1").await;
        insert_stream(&db, STREAM_B, "sha1").await;
        insert_member(&db, STREAM_A, "sha1", OID_SHA1, true).await;
        insert_member(&db, STREAM_B, "sha1", OID_SHA1, true).await;
        assert_eq!(
            service
                .read_delta_base(&db, STREAM_A, "sha1", OID_SHA1)
                .await
                .expect("own base"),
            Some(own.clone())
        );
        assert_eq!(
            service
                .read_delta_base(&db, STREAM_B, "sha1", OID_SHA1)
                .await
                .expect("other base"),
            Some(other)
        );
        let git_only = b"git-only-blob".to_vec();
        store
            .inner
            .put_stream(
                &ObjectKey {
                    namespace: ObjectNamespace::Git,
                    key: OID_BLOB.to_owned(),
                },
                git_only.clone().into_stream(),
                ObjectMeta {
                    size: git_only.len() as i64,
                    ..Default::default()
                },
            )
            .await
            .expect("git-only plant");
        assert_eq!(
            service
                .read_delta_base(&db, STREAM_A, "sha1", OID_BLOB)
                .await
                .expect("no git fallback"),
            None
        );
        let (mut git_stream, _) = store
            .inner
            .get_stream(&ObjectKey {
                namespace: ObjectNamespace::Git,
                key: OID_SHA1.to_owned(),
            })
            .await
            .expect("git remains");
        let git_chunk = git_stream
            .next()
            .await
            .expect("git chunk")
            .expect("git bytes");
        assert_eq!(git_chunk.as_ref(), git_bytes.as_slice());
        assert_ne!(own.as_slice(), git_bytes.as_slice());
    }

    async fn sql(db: &sea_orm::DatabaseConnection, statement: &str) {
        db.execute_unprepared(statement).await.expect("sql");
    }

    async fn insert_stream(db: &sea_orm::DatabaseConnection, stream_id: &str, hash_kind: &str) {
        let principal = uuid::Uuid::new_v4();
        let target = uuid::Uuid::new_v4();
        let epoch = uuid::Uuid::new_v4();
        sql(
            db,
            &format!("INSERT INTO trace_principal (id) VALUES ('{principal}')"),
        )
        .await;
        sql(
            db,
            &format!(
                "INSERT INTO trace_target (id, target_kind, project_path, active) \
                 VALUES ('{target}', 'native', '/p/{target}', true)"
            ),
        )
        .await;
        sql(
            db,
            &format!(
                "INSERT INTO trace_stream (
                    id, principal_id, target_id, source_repo_id, epoch_id, hash_kind
                 ) VALUES (
                    '{stream_id}', '{principal}', '{target}', 'source', '{epoch}', '{hash_kind}'
                 )"
            ),
        )
        .await;
    }

    async fn insert_member(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        hash_kind: &str,
        oid: &str,
        visible: bool,
    ) {
        let id = uuid::Uuid::new_v4();
        let flag = if visible { "true" } else { "false" };
        sql(
            db,
            &format!(
                "INSERT INTO trace_object (id, stream_id, hash_kind, oid, visible) \
                 VALUES ('{id}', '{stream_id}', '{hash_kind}', '{oid}', {flag})"
            ),
        )
        .await;
    }

    async fn set_storage_state(db: &sea_orm::DatabaseConnection, state: &str) {
        sql(
            db,
            &format!("UPDATE trace_storage_state SET state = '{state}' WHERE singleton"),
        )
        .await;
    }

    async fn storage_state(db: &sea_orm::DatabaseConnection) -> String {
        use sea_orm::{DatabaseBackend, Statement};
        let row = db
            .query_one_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT state AS v FROM trace_storage_state".to_owned(),
            ))
            .await
            .expect("state")
            .expect("state row");
        row.try_get("", "v").expect("state text")
    }

    fn oid_of(object_type: &str, raw: &[u8]) -> String {
        crate::jupiter::storage::trace_object_storage::git_object_oid("sha1", object_type, raw)
            .expect("oid")
    }

    fn far_deadline() -> std::time::Instant {
        std::time::Instant::now() + std::time::Duration::from_secs(30)
    }

    fn assert_closed(result: Result<Vec<Vec<u8>>, MegaError>) {
        let error = result.expect_err("closed");
        let text = error.to_string();
        assert!(
            matches!(error, MegaError::Traces(TracesError::ObjectIntegrity)),
            "{error:?}"
        );
        assert!(!text.contains("postgres://"), "{text}");
    }

    async fn insert_typed(
        db: &sea_orm::DatabaseConnection,
        stream_id: &str,
        oid: &str,
        object_type: &str,
        size: i64,
        raw: Option<&[u8]>,
    ) {
        use sea_orm::{ActiveModelTrait, Set};
        crate::callisto::trace_git_object::ActiveModel {
            stream_id: Set(stream_id.to_owned()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(oid.to_owned()),
            object_type: Set(object_type.to_owned()),
            size_bytes: Set(size),
            raw_bytes: Set(raw.map(|bytes| bytes.to_vec())),
        }
        .insert(db)
        .await
        .expect("typed row");
    }

    async fn plant_git(
        store: &crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
        oid: &str,
        bytes: &[u8],
    ) {
        store
            .inner
            .put_stream(
                &ObjectKey {
                    namespace: ObjectNamespace::Git,
                    key: oid.to_owned(),
                },
                bytes.to_vec().into_stream(),
                ObjectMeta {
                    size: bytes.len() as i64,
                    ..Default::default()
                },
            )
            .await
            .expect("git plant");
    }

    async fn read_public(
        db: &sea_orm::DatabaseConnection,
        store: &crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
        permits: &crate::jupiter::storage::trace_typed_storage::TypedReadPermits,
        stream_id: &str,
        oid: &str,
        control: &impl RawReadControl,
    ) -> Result<Vec<Vec<u8>>, MegaError> {
        read_objects(
            db,
            store,
            &[ObjectRead {
                stream_id,
                hash_kind: "sha1",
                oid,
            }],
            ReadAudience::Public,
            MissingObject::Reject,
            far_deadline(),
            permits,
            control,
        )
        .await
    }

    async fn read_private(
        db: &sea_orm::DatabaseConnection,
        store: &crate::jupiter::storage::object_storage::MegaObjectStorageWrapper,
        permits: &crate::jupiter::storage::trace_typed_storage::TypedReadPermits,
        stream_id: &str,
        oid: &str,
        sealed: &[&str],
    ) -> Result<Vec<Vec<u8>>, MegaError> {
        read_objects(
            db,
            store,
            &[ObjectRead {
                stream_id,
                hash_kind: "sha1",
                oid,
            }],
            ReadAudience::PublishPrivate { sealed },
            MissingObject::Reject,
            far_deadline(),
            permits,
            &IdleControl,
        )
        .await
    }

    struct HitCount(std::sync::Arc<std::sync::atomic::AtomicUsize>);

    impl RawReadControl for HitCount {
        fn check(&self) -> Result<(), MegaError> {
            Ok(())
        }

        async fn checkpoint(&self) -> Result<(), MegaError> {
            self.0.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(())
        }

        async fn run<T: Send>(
            &self,
            future: impl std::future::Future<Output = Result<T, MegaError>> + Send,
        ) -> Result<T, MegaError> {
            future.await
        }
    }

    struct Stall(std::sync::Arc<std::sync::atomic::AtomicBool>);

    impl RawReadControl for Stall {
        fn check(&self) -> Result<(), MegaError> {
            Ok(())
        }

        async fn checkpoint(&self) -> Result<(), MegaError> {
            self.0.store(true, std::sync::atomic::Ordering::SeqCst);
            std::future::pending::<()>().await;
            Ok(())
        }

        async fn run<T: Send>(
            &self,
            future: impl std::future::Future<Output = Result<T, MegaError>> + Send,
        ) -> Result<T, MegaError> {
            future.await
        }
    }

    async fn assert_slot_free(
        permits: &crate::jupiter::storage::trace_typed_storage::TypedReadPermits,
    ) {
        let permit = tokio::time::timeout(
            std::time::Duration::from_millis(500),
            permits.acquire_read(std::time::Instant::now() + std::time::Duration::from_secs(2)),
        )
        .await
        .expect("slot released")
        .expect("permit");
        drop(permit);
        assert_eq!(permits.held(), 0);
    }

    #[tokio::test]
    #[allow(clippy::too_many_lines)] // one exact test covers every read mode and both permit releases
    async fn trace_typed_read_by_mode() {
        use std::sync::{
            Arc,
            atomic::{AtomicBool, AtomicUsize, Ordering},
        };

        use crate::jupiter::storage::{
            trace_storage_state_storage::{PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode},
            trace_typed_storage::{
                TYPED_WRITE_BATCH_MAX_BYTES, TypedBatchObject, TypedReadPermits,
                split_typed_read_batches,
            },
        };

        let ones = vec![TypedBatchObject { raw_bytes: 1 }; 129];
        assert_eq!(
            split_typed_read_batches(&ones).expect("count split"),
            vec![0..128, 128..129]
        );
        assert_eq!(
            split_typed_read_batches(&[
                TypedBatchObject {
                    raw_bytes: TYPED_WRITE_BATCH_MAX_BYTES,
                },
                TypedBatchObject { raw_bytes: 1 },
            ])
            .expect("byte split"),
            vec![0..1, 1..2]
        );

        let (_dir, db) = open_db().await;
        let store = mock_object_storage();
        let service = TraceObjectService::new(store.clone());
        let stream = uuid::Uuid::new_v4().to_string();
        let other = uuid::Uuid::new_v4().to_string();
        insert_stream(&db, &stream, "sha1").await;
        insert_stream(&db, &other, "sha1").await;
        let permits = TypedReadPermits::new(4);

        let legacy = b"legacy-object-key";
        let legacy_oid = "11".repeat(20);
        service
            .put_raw(&stream, "sha1", &legacy_oid, legacy)
            .await
            .expect("legacy put");
        insert_member(&db, &stream, "sha1", &legacy_oid, true).await;
        for state in ["legacy", "importing", "ready"] {
            set_storage_state(&db, state).await;
            assert_eq!(
                read_public(&db, &store, &permits, &stream, &legacy_oid, &IdleControl)
                    .await
                    .expect(state),
                vec![legacy.to_vec()]
            );
        }
        set_storage_state(&db, "legacy").await;
        assert_eq!(permits.held(), 0);

        let delta = b"same-stream-delta";
        let delta_oid = "22".repeat(20);
        service
            .put_raw(&stream, "sha1", &delta_oid, delta)
            .await
            .expect("delta put");
        assert_eq!(
            service
                .read_delta_base(&db, &stream, "sha1", &delta_oid)
                .await
                .expect("delta absent"),
            None
        );
        insert_member(&db, &stream, "sha1", &delta_oid, true).await;
        assert_eq!(
            service
                .read_delta_base(&db, &stream, "sha1", &delta_oid)
                .await
                .expect("delta present"),
            Some(delta.to_vec())
        );
        service
            .put_raw(&other, "sha1", &delta_oid, b"other-delta")
            .await
            .expect("other delta");
        plant_git(&store, &delta_oid, b"git-delta").await;
        assert_eq!(
            service
                .read_delta_base(&db, &other, "sha1", &delta_oid)
                .await
                .expect("other stream"),
            None
        );
        assert_eq!(
            service
                .read_delta_base(&db, &stream, "sha1", &delta_oid)
                .await
                .expect("still own"),
            Some(delta.to_vec())
        );

        let fetch_body = b"fetch-visible-body";
        let fetch_oid = oid_of("blob", fetch_body);
        service
            .put_raw(&stream, "sha1", &fetch_oid, fetch_body)
            .await
            .expect("fetch put");
        insert_member(&db, &stream, "sha1", &fetch_oid, true).await;
        let verified = service
            .read_fetch_member(&db, &stream, "sha1", &fetch_oid, &IdleControl)
            .await
            .expect("fetch member");
        assert_eq!(verified.bytes(), fetch_body);
        let bogus = "33".repeat(20);
        service
            .put_raw(&stream, "sha1", &bogus, b"not-the-git-object")
            .await
            .expect("bogus put");
        insert_member(&db, &stream, "sha1", &bogus, true).await;
        assert!(matches!(
            service
                .read_fetch_member(&db, &stream, "sha1", &bogus, &IdleControl)
                .await,
            Err(MegaError::Traces(TracesError::ObjectIntegrity))
        ));

        let hidden_oid = "44".repeat(20);
        service
            .put_raw(&stream, "sha1", &hidden_oid, b"hidden-body")
            .await
            .expect("hidden put");
        insert_member(&db, &stream, "sha1", &hidden_oid, false).await;
        assert_closed(read_public(&db, &store, &permits, &stream, &hidden_oid, &IdleControl).await);
        let absent_oid = "55".repeat(20);
        service
            .put_raw(&stream, "sha1", &absent_oid, b"no-membership")
            .await
            .expect("absent put");
        assert_closed(read_public(&db, &store, &permits, &stream, &absent_oid, &IdleControl).await);

        let sealed_body = b"sealed-only-body";
        let sealed_oid = "66".repeat(20);
        service
            .put_raw(&stream, "sha1", &sealed_oid, sealed_body)
            .await
            .expect("sealed put");
        let upper = sealed_oid.to_ascii_uppercase();
        assert_eq!(
            read_private(
                &db,
                &store,
                &permits,
                &stream,
                &sealed_oid,
                &[upper.as_str()]
            )
            .await
            .expect("sealed"),
            vec![sealed_body.to_vec()]
        );
        assert_closed(read_public(&db, &store, &permits, &stream, &sealed_oid, &IdleControl).await);
        let neither = "77".repeat(20);
        service
            .put_raw(&stream, "sha1", &neither, b"neither-body")
            .await
            .expect("neither put");
        assert_closed(read_private(&db, &store, &permits, &stream, &neither, &[]).await);
        let visible_private = b"visible-private";
        let visible_oid = "88".repeat(20);
        service
            .put_raw(&stream, "sha1", &visible_oid, visible_private)
            .await
            .expect("visible private put");
        insert_member(&db, &stream, "sha1", &visible_oid, true).await;
        assert_eq!(
            read_private(&db, &store, &permits, &stream, &visible_oid, &[])
                .await
                .expect("visible private"),
            vec![visible_private.to_vec()]
        );
        let foreign_oid = "99".repeat(20);
        service
            .put_raw(&other, "sha1", &foreign_oid, b"foreign-visible")
            .await
            .expect("foreign put");
        insert_member(&db, &other, "sha1", &foreign_oid, true).await;
        assert_closed(
            read_public(&db, &store, &permits, &stream, &foreign_oid, &IdleControl).await,
        );
        assert_closed(read_private(&db, &store, &permits, &stream, &foreign_oid, &[]).await);

        let batch_a = "a1".repeat(20);
        let batch_b = "a2".repeat(20);
        service
            .put_raw(&stream, "sha1", &batch_a, b"batch-a")
            .await
            .expect("batch a");
        service
            .put_raw(&stream, "sha1", &batch_b, b"batch-b")
            .await
            .expect("batch b");
        insert_member(&db, &stream, "sha1", &batch_a, true).await;
        insert_member(&db, &stream, "sha1", &batch_b, true).await;
        let one = TypedReadPermits::new(1);
        let hits = Arc::new(AtomicUsize::new(0));
        let loaded = read_objects(
            &db,
            &store,
            &[
                ObjectRead {
                    stream_id: &stream,
                    hash_kind: "sha1",
                    oid: &batch_a,
                },
                ObjectRead {
                    stream_id: &stream,
                    hash_kind: "sha1",
                    oid: &batch_b,
                },
            ],
            ReadAudience::Public,
            MissingObject::Reject,
            far_deadline(),
            &one,
            &HitCount(Arc::clone(&hits)),
        )
        .await
        .expect("two batches");
        assert_eq!(loaded, vec![b"batch-a".to_vec(), b"batch-b".to_vec()]);
        assert_eq!(hits.load(Ordering::SeqCst), 2);
        assert_eq!(one.held(), 0);
        assert_slot_free(&one).await;

        let cancel_oid = "b1".repeat(20);
        insert_member(&db, &stream, "sha1", &cancel_oid, true).await;
        let cancel_permits = Arc::new(TypedReadPermits::new(1));
        let entered = Arc::new(AtomicBool::new(false));
        let db_cancel = db.clone();
        let store_cancel = store.clone();
        let permits_cancel = Arc::clone(&cancel_permits);
        let entered_cancel = Arc::clone(&entered);
        let stream_cancel = stream.clone();
        let task = tokio::spawn(async move {
            read_public(
                &db_cancel,
                &store_cancel,
                &permits_cancel,
                &stream_cancel,
                &cancel_oid,
                &Stall(entered_cancel),
            )
            .await
        });
        let give_up = std::time::Instant::now() + std::time::Duration::from_secs(15);
        while !entered.load(Ordering::SeqCst) {
            assert!(
                std::time::Instant::now() < give_up,
                "checkpoint did not run"
            );
            tokio::task::yield_now().await;
        }
        assert_eq!(cancel_permits.held(), 1);
        task.abort();
        assert!(task.await.expect_err("aborted").is_cancelled());
        assert_eq!(cancel_permits.held(), 0);
        assert_slot_free(&cancel_permits).await;

        let contend_oid = "b2".repeat(20);
        insert_member(&db, &stream, "sha1", &contend_oid, true).await;
        service
            .put_raw(&stream, "sha1", &contend_oid, b"contend")
            .await
            .expect("contend put");
        let contended = TypedReadPermits::new(1);
        let external = contended
            .acquire_read(std::time::Instant::now() + std::time::Duration::from_secs(5))
            .await
            .expect("external permit");
        assert_eq!(contended.held(), 1);
        let timed_out = read_objects(
            &db,
            &store,
            &[ObjectRead {
                stream_id: &stream,
                hash_kind: "sha1",
                oid: &contend_oid,
            }],
            ReadAudience::Public,
            MissingObject::Reject,
            std::time::Instant::now() + std::time::Duration::from_millis(400),
            &contended,
            &IdleControl,
        )
        .await
        .expect_err("contended");
        assert!(
            matches!(timed_out, MegaError::Traces(TracesError::QueryTimeout)),
            "{timed_out:?}"
        );
        assert!(!timed_out.to_string().contains("postgres://"));
        assert_eq!(contended.held(), 1);
        drop(external);
        assert_eq!(contended.held(), 0);
        assert_slot_free(&contended).await;

        let commit_raw = b"tree abc\n\nactive-commit\n";
        let commit = service
            .write_typed_object(&db, &stream, "sha1", "commit", commit_raw, far_deadline())
            .await
            .expect("commit row");
        insert_member(&db, &stream, "sha1", &commit.oid, true).await;
        let commit_decoy = b"object-key-decoy-commit";
        service
            .put_raw(&stream, "sha1", &commit.oid, commit_decoy)
            .await
            .expect("commit decoy");
        plant_git(&store, &commit.oid, b"git-commit-decoy").await;
        service
            .put_raw(&other, "sha1", &commit.oid, b"other-commit-decoy")
            .await
            .expect("other commit");

        let tree_raw = b"tree-payload";
        let tree = service
            .write_typed_object(&db, &stream, "sha1", "tree", tree_raw, far_deadline())
            .await
            .expect("tree row");
        insert_member(&db, &stream, "sha1", &tree.oid, true).await;
        service
            .put_raw(&stream, "sha1", &tree.oid, b"tree-key-decoy")
            .await
            .expect("tree decoy");

        let blob_raw = b"active-blob-body";
        let blob = service
            .write_typed_object(&db, &stream, "sha1", "blob", blob_raw, far_deadline())
            .await
            .expect("blob row");
        insert_member(&db, &stream, "sha1", &blob.oid, true).await;
        service
            .put_raw(&other, "sha1", &blob.oid, b"other-blob-body")
            .await
            .expect("other blob");
        plant_git(&store, &blob.oid, b"git-blob-body").await;

        let forged_raw = b"forged-commit-raw";
        let forged_oid = "ab".repeat(20);
        assert_ne!(oid_of("commit", forged_raw), forged_oid);
        insert_typed(
            &db,
            &stream,
            &forged_oid,
            "commit",
            forged_raw.len() as i64,
            Some(forged_raw),
        )
        .await;
        insert_member(&db, &stream, "sha1", &forged_oid, true).await;
        service
            .put_raw(&stream, "sha1", &forged_oid, b"forged-object-key")
            .await
            .expect("forged key");
        plant_git(&store, &forged_oid, b"forged-git-key").await;

        let missing_typed = "cd".repeat(20);
        insert_member(&db, &stream, "sha1", &missing_typed, true).await;
        service
            .put_raw(&stream, "sha1", &missing_typed, b"missing-typed-decoy")
            .await
            .expect("missing typed key");
        plant_git(&store, &missing_typed, b"missing-typed-git").await;

        let short = b"short";
        let short_oid = oid_of("blob", short);
        service
            .put_raw(&stream, "sha1", &short_oid, short)
            .await
            .expect("short blob");
        insert_typed(&db, &stream, &short_oid, "blob", 99, None).await;
        insert_member(&db, &stream, "sha1", &short_oid, true).await;

        sql(
            &db,
            "ALTER TABLE trace_git_object DROP CONSTRAINT trace_git_object_raw",
        )
        .await;
        let stored_oid = "ef".repeat(20);
        insert_typed(&db, &stream, &stored_oid, "blob", 4, Some(b"nope")).await;
        insert_member(&db, &stream, "sha1", &stored_oid, true).await;
        service
            .put_raw(&stream, "sha1", &stored_oid, b"stored-blob-decoy")
            .await
            .expect("stored decoy");

        set_storage_state(&db, "active").await;
        assert_eq!(PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode::TypedV2);
        let active_permits = TypedReadPermits::new(1);
        assert_eq!(
            read_public(
                &db,
                &store,
                &active_permits,
                &stream,
                &commit.oid,
                &IdleControl
            )
            .await
            .expect("active commit"),
            vec![commit_raw.to_vec()]
        );
        assert_eq!(
            read_public(
                &db,
                &store,
                &active_permits,
                &stream,
                &tree.oid,
                &IdleControl
            )
            .await
            .expect("active tree"),
            vec![tree_raw.to_vec()]
        );
        assert_eq!(
            read_public(
                &db,
                &store,
                &active_permits,
                &stream,
                &blob.oid,
                &IdleControl
            )
            .await
            .expect("active blob"),
            vec![blob_raw.to_vec()]
        );
        assert_eq!(active_permits.held(), 0);
        assert_eq!(storage_state(&db).await, "active");
        assert_eq!(
            service
                .get_raw(&other, "sha1", &blob.oid)
                .await
                .expect("other blob remains"),
            Some(b"other-blob-body".to_vec())
        );

        let forged_permits = TypedReadPermits::new(1);
        assert_closed(
            read_public(
                &db,
                &store,
                &forged_permits,
                &stream,
                &forged_oid,
                &IdleControl,
            )
            .await,
        );
        assert_eq!(forged_permits.held(), 0);
        assert_slot_free(&forged_permits).await;
        assert_closed(
            read_public(
                &db,
                &store,
                &active_permits,
                &stream,
                &missing_typed,
                &IdleControl,
            )
            .await,
        );
        assert_eq!(
            service
                .get_raw(&stream, "sha1", &missing_typed)
                .await
                .expect("decoy remains"),
            Some(b"missing-typed-decoy".to_vec())
        );
        let size_permits = TypedReadPermits::new(1);
        assert_closed(
            read_public(
                &db,
                &store,
                &size_permits,
                &stream,
                &short_oid,
                &IdleControl,
            )
            .await,
        );
        assert_eq!(size_permits.held(), 0);
        assert_slot_free(&size_permits).await;
        assert_closed(
            read_public(
                &db,
                &store,
                &active_permits,
                &stream,
                &stored_oid,
                &IdleControl,
            )
            .await,
        );
        assert_eq!(storage_state(&db).await, "active");
        assert_eq!(active_permits.held(), 0);
    }

    #[tokio::test]
    async fn trace_typed_raw_api_boundary() {
        use crate::jupiter::{
            service::trace_index_worker::TraceIndexWorker,
            storage::trace_storage_state_storage::{PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode},
        };

        let dir = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(dir.path()).await;
        apply_migrations(&db, true).await.expect("migrations");
        let store = mock_object_storage();
        let stream = "44444444-4444-4444-8444-444444444444";
        insert_stream(&db, stream, "sha1").await;
        let body = b"trb17-boundary";
        let oid = oid_of("blob", body);
        crate::jupiter::storage::trace_object_storage::put_raw(&store, stream, "sha1", &oid, body)
            .await
            .expect("store");
        insert_member(&db, stream, "sha1", &oid, true).await;
        let worker =
            TraceIndexWorker::production(db.clone(), store.clone(), PRODUCTION_TYPED_WRITE_MODE);
        assert_eq!(worker.write_mode(), TypedWriteMode::TypedV2);
        let loaded = worker
            .objects()
            .read_fetch_member(
                worker
                    .objects()
                    .connection()
                    .expect("production connection"),
                stream,
                "sha1",
                &oid,
                &IdleControl,
            )
            .await
            .expect("legacy member");
        assert_eq!(loaded.bytes(), body);
        assert!(
            TraceObjectService::new(store.clone())
                .connection()
                .is_none()
        );
        set_storage_state(&db, "active").await;
        match worker
            .objects()
            .read_fetch_member(
                worker
                    .objects()
                    .connection()
                    .expect("production connection"),
                stream,
                "sha1",
                &oid,
                &IdleControl,
            )
            .await
        {
            Err(error) => assert_closed(Err(error)),
            Ok(_) => panic!("active read returned bytes"),
        }
        assert_eq!(storage_state(&db).await, "active");
        assert_eq!(
            crate::jupiter::storage::trace_object_storage::get_raw(&store, stream, "sha1", &oid)
                .await
                .expect("key remains"),
            Some(body.to_vec())
        );
    }

    #[tokio::test]
    async fn trace_typed_constructor_inventory() {
        use crate::jupiter::storage::trace_storage_state_storage::{
            PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode,
        };

        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let read = |path: &str| std::fs::read_to_string(root.join(path)).expect(path);
        let cli = read("src/commands/traces.rs");
        let context = read("src/context/mod.rs");
        let worker = read("src/jupiter/service/trace_index_worker.rs");
        for source in [&cli, &context] {
            assert!(source.contains("TraceIndexWorker::production"));
            assert!(source.contains("PRODUCTION_TYPED_WRITE_MODE"));
            assert!(!source.contains("TraceObjectService::new"));
            assert!(!source.contains("TraceIndexWorker::new"));
        }
        let production = worker
            .find("pub fn production(")
            .expect("production constructor");
        let tests = worker.find("#[cfg(test)]").expect("test module");
        assert!(production < tests);
        let body = &worker[production..tests];
        assert!(body.contains("TraceObjectService::with_db"));
        assert!(body.contains("write_mode"));
        assert!(!body.contains("TraceObjectService::new"));
        assert!(worker[tests..].contains("TraceObjectService::new"));
        assert_eq!(PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode::TypedV2);
    }
}
