//! SQL receipt identity for the existing trunk queue adapter.
//!
//! This is not a complete namespace/projection publication implementation.

use std::sync::atomic::{AtomicU64, Ordering};

use sea_orm::{
    ActiveModelTrait, ActiveValue::Set, ColumnTrait, ConnectionTrait, DatabaseTransaction, DbErr,
    EntityTrait, QueryFilter, Statement, TransactionTrait,
};
use sha2::{Digest, Sha256};

use crate::{
    callisto::{
        mst2_publication, mst2_publication_outbox, mst2_queue_noop_receipt, push_queue,
        sea_orm_active_enums::PushQueueKindEnum,
    },
    common::utils::MEGA_BRANCH_NAME,
    jupiter::storage::{base_storage::StorageConnector, mono_storage::MonoStorage},
};

const WRITER_FLOOR: &str = "@mst2/writer-floor";
const REQUEST_DIGEST_VERSION: i32 = 1;
const REQUEST_DIGEST_EPOCH_TAG: i64 = 1;

static WRITER_EPOCH_FENCED_TOTAL: AtomicU64 = AtomicU64::new(0);

pub(crate) fn writer_epoch_fenced_total() -> u64 {
    WRITER_EPOCH_FENCED_TOTAL.load(Ordering::Relaxed)
}

pub(crate) fn record_writer_epoch_fenced(
    namespace: &str,
    writer_epoch: i64,
    current_epoch: i64,
    stage: &str,
) {
    let total = WRITER_EPOCH_FENCED_TOTAL.fetch_add(1, Ordering::Relaxed) + 1;
    tracing::warn!(
        event = "WriterEpochFenced",
        metric = "mst2_writer_epoch_fenced_total",
        mst2_writer_epoch_fenced_total = total,
        namespace = %namespace,
        writer_epoch,
        current_epoch,
        stage = stage,
        "WriterEpochFenced: writer epoch {} is behind namespace epoch {} for {}",
        writer_epoch,
        current_epoch,
        namespace
    );
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ComposedPublicationPosition {
    pub(crate) composed_id: String,
    pub(crate) sequence: i64,
    pub(crate) epoch: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct WriterEpochAdvanceResult {
    pub(crate) previous_epoch: i64,
    pub(crate) new_epoch: i64,
    pub(crate) updated_namespaces: u64,
    pub(crate) native_head_updated: bool,
}

#[derive(Debug, thiserror::Error)]
pub(crate) enum PublicationReceiptError {
    #[error("MST2_PUBLICATION_CONFLICT: {0}")]
    Conflict(String),
    #[error("MST2_PUBLICATION_LEGACY_RECEIPT: operation {0} has no supported request digest")]
    LegacyReceipt(String),
    #[error("MST2_PUBLICATION_INTEGRITY_ERROR: {0}")]
    Integrity(String),
    #[error(transparent)]
    Database(#[from] DbErr),
}

/// Constructed from a server-persisted queue row, never a client digest.
#[derive(Debug, Clone)]
pub(crate) struct PublicationRequest {
    operation_id: String,
    namespace: String,
    writer_kind: String,
    writer_epoch: i64,
    request_digest: String,
    legacy_operation_id: Option<String>,
    is_noop: bool,
}

impl PublicationRequest {
    pub(crate) fn from_trunk_queue(
        row: &push_queue::Model,
    ) -> Result<Self, PublicationReceiptError> {
        Self::from_trunk_queue_with_epoch(row, 1)
    }

    pub(crate) fn from_trunk_queue_with_epoch(
        row: &push_queue::Model,
        writer_epoch: i64,
    ) -> Result<Self, PublicationReceiptError> {
        if row.id <= 0 || row.operation_id.is_empty() {
            return Err(PublicationReceiptError::Integrity(
                "invalid queue operation identity".into(),
            ));
        }
        if writer_epoch <= 0 {
            return Err(PublicationReceiptError::Integrity(
                "writer epoch must be positive".into(),
            ));
        }
        mst2_codec::descriptor::validate_scope(&row.path)
            .map_err(|error| PublicationReceiptError::Integrity(error.to_string()))?;
        let writer_kind = match &row.kind {
            PushQueueKindEnum::Push => "trunk_push",
            PushQueueKindEnum::Merge => {
                if row.payload.get("cl_link").is_some() {
                    "trunk_merge"
                } else {
                    "trunk_merge_stub"
                }
            }
            PushQueueKindEnum::Attach => {
                if row.payload.get("op").and_then(serde_json::Value::as_str) == Some("detach") {
                    "trunk_detach"
                } else {
                    "trunk_attach"
                }
            }
        };
        let operation_id = format!("mst2:trunk-queue:{}", row.id);
        let mut hash = request_hasher(&operation_id, &row.path, writer_kind);
        hash_field(&mut hash, row.operation_id.as_bytes());
        hash_field(&mut hash, MEGA_BRANCH_NAME.as_bytes());
        // ImportRepo attach/detach passes an advisory current root `old_id` at
        // enqueue time; command preconditions are already canonicalized inside
        // `row.payload`, so genuine replays remain stable even if `/` moves.
        if row.kind != PushQueueKindEnum::Attach {
            hash_field(&mut hash, row.old_id.as_bytes());
        }
        hash_field(&mut hash, row.new_id.as_bytes());
        hash.update([u8::from(row.requester.is_some())]);
        if let Some(actor) = &row.requester {
            hash_field(&mut hash, actor.as_bytes());
        }
        hash_json(&mut hash, &row.payload);
        Ok(Self {
            operation_id,
            namespace: row.path.clone(),
            writer_kind: writer_kind.to_string(),
            writer_epoch,
            request_digest: format!("sha256:{}", hex::encode(hash.finalize())),
            legacy_operation_id: Some(row.operation_id.clone()),
            is_noop: row.kind == PushQueueKindEnum::Push
                && row.old_id == row.new_id
                && row.payload.get("n").and_then(serde_json::Value::as_u64) == Some(0),
        })
    }

    pub(crate) fn for_writer(
        operation_id: impl Into<String>,
        namespace: impl Into<String>,
        writer_kind: impl Into<String>,
        digest_parts: &[&[u8]],
        writer_epoch: i64,
    ) -> Result<Self, PublicationReceiptError> {
        let operation_id = operation_id.into();
        let namespace = namespace.into();
        let writer_kind = writer_kind.into();
        if operation_id.is_empty() || writer_kind.is_empty() || writer_epoch <= 0 {
            return Err(PublicationReceiptError::Integrity(
                "invalid writer publication identity".into(),
            ));
        }
        mst2_codec::descriptor::validate_scope(&namespace)
            .map_err(|error| PublicationReceiptError::Integrity(error.to_string()))?;
        let mut hash = request_hasher(&operation_id, &namespace, &writer_kind);
        for part in digest_parts {
            hash_field(&mut hash, part);
        }
        Ok(Self {
            operation_id,
            namespace,
            writer_kind,
            writer_epoch,
            request_digest: format!("sha256:{}", hex::encode(hash.finalize())),
            legacy_operation_id: None,
            is_noop: false,
        })
    }

    #[cfg(test)]
    pub(crate) fn with_writer_epoch(mut self, writer_epoch: i64) -> Self {
        self.writer_epoch = writer_epoch;
        self
    }

    #[cfg(test)]
    pub(crate) fn for_test(
        operation_id: &str,
        namespace: &str,
        old: &str,
        new: &str,
        writer_kind: &str,
    ) -> Self {
        let mut hash = request_hasher(operation_id, namespace, writer_kind);
        hash_field(&mut hash, old.as_bytes());
        hash_field(&mut hash, new.as_bytes());
        Self {
            operation_id: operation_id.to_owned(),
            namespace: namespace.to_owned(),
            writer_kind: writer_kind.to_owned(),
            writer_epoch: 1,
            request_digest: format!("sha256:{}", hex::encode(hash.finalize())),
            legacy_operation_id: None,
            is_noop: false,
        }
    }
}

fn request_hasher(operation_id: &str, namespace: &str, writer_kind: &str) -> Sha256 {
    let mut hash = Sha256::new();
    hash.update(b"mega.mst2.trunk-queue-request\0");
    hash.update(REQUEST_DIGEST_VERSION.to_le_bytes());
    hash.update(REQUEST_DIGEST_EPOCH_TAG.to_le_bytes());
    hash_field(&mut hash, operation_id.as_bytes());
    hash_field(&mut hash, namespace.as_bytes());
    hash_field(&mut hash, writer_kind.as_bytes());
    hash
}

fn hash_field(hash: &mut Sha256, bytes: &[u8]) {
    hash.update((bytes.len() as u64).to_le_bytes());
    hash.update(bytes);
}

fn hash_json(hash: &mut Sha256, value: &serde_json::Value) {
    use serde_json::Value;
    match value {
        Value::Null => hash.update([0]),
        Value::Bool(value) => hash.update([1, u8::from(*value)]),
        Value::Number(value) => {
            hash.update([2]);
            hash_field(hash, value.to_string().as_bytes());
        }
        Value::String(value) => {
            hash.update([3]);
            hash_field(hash, value.as_bytes());
        }
        Value::Array(values) => {
            hash.update([4]);
            hash.update((values.len() as u64).to_le_bytes());
            for value in values {
                hash_json(hash, value);
            }
        }
        Value::Object(values) => {
            hash.update([5]);
            hash.update((values.len() as u64).to_le_bytes());
            let mut keys: Vec<_> = values.keys().collect();
            keys.sort_unstable();
            for key in keys {
                hash_field(hash, key.as_bytes());
                hash_json(hash, &values[key]);
            }
        }
    }
}

#[derive(Debug)]
pub(crate) struct CommittedPublication {
    pub(crate) receipt: mst2_publication::Model,
    pub(crate) outbox: mst2_publication_outbox::Model,
}

#[derive(Debug)]
pub(crate) enum PublicationPreparation {
    Prepared(PreparedPublication),
    AlreadyCommitted(CommittedPublication),
    AlreadyCommittedNoop(mst2_queue_noop_receipt::Model),
}

/// The SQL transaction id prevents finalizing a reservation in another txn.
#[derive(Debug)]
pub(crate) struct PreparedPublication {
    request: PublicationRequest,
    sequence: i64,
    observed_epoch: i64,
    transaction_id: i64,
}

async fn validate_committed_publication(
    txn: &DatabaseTransaction,
    request: &PublicationRequest,
    receipt: mst2_publication::Model,
) -> Result<CommittedPublication, PublicationReceiptError> {
    if receipt.namespace != request.namespace {
        return Err(PublicationReceiptError::Conflict(
            "operation belongs to another namespace".into(),
        ));
    }
    if receipt.request_digest_version != Some(REQUEST_DIGEST_VERSION)
        || receipt.request_digest.is_none()
    {
        return Err(PublicationReceiptError::LegacyReceipt(
            request.operation_id.clone(),
        ));
    }
    if receipt.writer_epoch <= 0 {
        return Err(PublicationReceiptError::Integrity(
            "receipt writer epoch must be positive".into(),
        ));
    }
    if request.writer_epoch < receipt.writer_epoch {
        record_writer_epoch_fenced(
            &request.namespace,
            request.writer_epoch,
            receipt.writer_epoch,
            "replay_publication",
        );
        return Err(PublicationReceiptError::Conflict(format!(
            "WriterEpochFenced: writer epoch is fenced ({} < receipt epoch {})",
            request.writer_epoch, receipt.writer_epoch
        )));
    }
    if receipt.writer_kind != request.writer_kind
        || receipt.request_digest.as_deref() != Some(request.request_digest.as_str())
    {
        return Err(PublicationReceiptError::Conflict(
            "operation request changed".into(),
        ));
    }
    let outbox = mst2_publication_outbox::Entity::find()
        .filter(mst2_publication_outbox::Column::OperationId.eq(&request.operation_id))
        .one(txn)
        .await?
        .ok_or_else(|| PublicationReceiptError::Integrity("receipt outbox missing".into()))?;
    if outbox.namespace != receipt.namespace || outbox.sequence != receipt.sequence {
        return Err(PublicationReceiptError::Integrity(
            "receipt outbox identity mismatch".into(),
        ));
    }
    Ok(CommittedPublication { receipt, outbox })
}

async fn reject_legacy_queue_receipt(
    txn: &DatabaseTransaction,
    legacy_operation_id: Option<&str>,
    namespace: &str,
) -> Result<(), PublicationReceiptError> {
    if let Some(legacy_id) = legacy_operation_id
        && let Some(legacy) = mst2_publication::Entity::find()
            .filter(mst2_publication::Column::OperationId.eq(legacy_id))
            .filter(mst2_publication::Column::Namespace.eq(namespace))
            .one(txn)
            .await?
        && (legacy.request_digest_version != Some(REQUEST_DIGEST_VERSION)
            || legacy.request_digest.is_none())
    {
        return Err(PublicationReceiptError::LegacyReceipt(legacy_id.to_owned()));
    }
    Ok(())
}

enum RecordedOperation {
    Publication(mst2_publication::Model),
    Noop(mst2_queue_noop_receipt::Model),
}

async fn find_committed_operation(
    txn: &DatabaseTransaction,
    operation_id: &str,
) -> Result<Option<RecordedOperation>, PublicationReceiptError> {
    let publication = mst2_publication::Entity::find()
        .filter(mst2_publication::Column::OperationId.eq(operation_id))
        .one(txn)
        .await?;
    let noop = mst2_queue_noop_receipt::Entity::find()
        .filter(mst2_queue_noop_receipt::Column::OperationId.eq(operation_id))
        .one(txn)
        .await?;
    match (publication, noop) {
        (Some(_), Some(_)) => Err(PublicationReceiptError::Integrity(
            "operation has both publication and no-op receipts".into(),
        )),
        (Some(receipt), None) => Ok(Some(RecordedOperation::Publication(receipt))),
        (None, Some(receipt)) => Ok(Some(RecordedOperation::Noop(receipt))),
        (None, None) => Ok(None),
    }
}

async fn validate_committed_operation(
    txn: &DatabaseTransaction,
    request: &PublicationRequest,
    existing: RecordedOperation,
) -> Result<PublicationPreparation, PublicationReceiptError> {
    match existing {
        RecordedOperation::Publication(receipt) => Ok(PublicationPreparation::AlreadyCommitted(
            validate_committed_publication(txn, request, receipt).await?,
        )),
        RecordedOperation::Noop(receipt) => {
            if receipt.writer_epoch <= 0 {
                return Err(PublicationReceiptError::Integrity(
                    "no-op receipt writer epoch must be positive".into(),
                ));
            }
            if request.writer_epoch < receipt.writer_epoch {
                record_writer_epoch_fenced(
                    &request.namespace,
                    request.writer_epoch,
                    receipt.writer_epoch,
                    "replay_noop",
                );
                return Err(PublicationReceiptError::Conflict(format!(
                    "WriterEpochFenced: writer epoch is fenced ({} < no-op receipt epoch {})",
                    request.writer_epoch, receipt.writer_epoch
                )));
            }
            let allows_runtime_noop = request.is_noop
                || matches!(
                    request.writer_kind.as_str(),
                    "trunk_attach" | "trunk_detach" | "trunk_merge"
                );
            if receipt.namespace != request.namespace
                || receipt.writer_kind != request.writer_kind
                || !allows_runtime_noop
                || receipt.request_digest != request.request_digest
            {
                return Err(PublicationReceiptError::Conflict(
                    "operation request changed".into(),
                ));
            }
            if receipt.request_digest_version != REQUEST_DIGEST_VERSION {
                return Err(PublicationReceiptError::LegacyReceipt(
                    request.operation_id.clone(),
                ));
            }
            if mst2_publication_outbox::Entity::find()
                .filter(mst2_publication_outbox::Column::OperationId.eq(&request.operation_id))
                .one(txn)
                .await?
                .is_some()
            {
                return Err(PublicationReceiptError::Integrity(
                    "no-op operation has a publication outbox".into(),
                ));
            }
            Ok(PublicationPreparation::AlreadyCommittedNoop(receipt))
        }
    }
}

impl MonoStorage {
    /// Queue admission can replay Done without executing B3; audit that path too.
    pub(crate) async fn validate_queue_publication_replay_in_txn(
        &self,
        txn: &DatabaseTransaction,
        candidate: &push_queue::Model,
    ) -> Result<(), PublicationReceiptError> {
        self.validate_queue_publication_replay_with_epoch_in_txn(txn, candidate, 1)
            .await
    }

    pub(crate) async fn validate_queue_publication_replay_with_epoch_in_txn(
        &self,
        txn: &DatabaseTransaction,
        candidate: &push_queue::Model,
        writer_epoch: i64,
    ) -> Result<(), PublicationReceiptError> {
        let operation_id = format!("mst2:trunk-queue:{}", candidate.id);
        let Some(existing) = find_committed_operation(txn, &operation_id).await? else {
            reject_legacy_queue_receipt(txn, Some(&candidate.operation_id), &candidate.path)
                .await?;
            return Ok(());
        };
        let request = PublicationRequest::from_trunk_queue_with_epoch(candidate, writer_epoch)?;
        if let RecordedOperation::Publication(receipt) = &existing {
            self.validate_native_historical_receipt_in_txn(txn, receipt)
                .await?;
        }
        validate_committed_operation(txn, &request, existing).await?;
        Ok(())
    }

    // Take this lock in a separate statement so READ COMMITTED observes an
    // advance that finished while the writer was waiting, even on first use.
    async fn lock_writer_floor_in_txn(
        &self,
        txn: &DatabaseTransaction,
    ) -> Result<i64, PublicationReceiptError> {
        txn.execute_unprepared("LOCK TABLE mst2_namespace_seq IN ROW EXCLUSIVE MODE")
            .await?;
        Ok(txn
            .query_one_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "SELECT epoch FROM mst2_namespace_seq WHERE namespace = $1",
                [WRITER_FLOOR.into()],
            ))
            .await?
            .map(|row| row.try_get("", "epoch"))
            .transpose()?
            .unwrap_or(0))
    }

    /// Lock `@mst2/writer-floor` inside `txn` and fence writers below it.
    pub(crate) async fn check_writer_floor_in_txn(
        &self,
        txn: &DatabaseTransaction,
        namespace: &str,
        writer_epoch: i64,
    ) -> Result<(), PublicationReceiptError> {
        if writer_epoch <= 0 {
            return Err(PublicationReceiptError::Integrity(
                "writer epoch must be positive".into(),
            ));
        }
        let floor = self.lock_writer_floor_in_txn(txn).await?;
        if writer_epoch < floor {
            record_writer_epoch_fenced(namespace, writer_epoch, floor, "writer_floor");
            return Err(PublicationReceiptError::Conflict(format!(
                "WriterEpochFenced: writer epoch is fenced ({writer_epoch} < global floor {floor})"
            )));
        }
        Ok(())
    }

    /// Lock before any business ref write, then recheck immutable receipt identity.
    pub(crate) async fn begin_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        request: PublicationRequest,
    ) -> Result<PublicationPreparation, PublicationReceiptError> {
        self.check_writer_floor_in_txn(txn, &request.namespace, request.writer_epoch)
            .await?;
        txn.execute_raw(Statement::from_sql_and_values(
            txn.get_database_backend(),
            "INSERT INTO mst2_namespace_seq (namespace, sequence, epoch) VALUES ($1, 0, $2) \
             ON CONFLICT (namespace) DO NOTHING",
            [
                request.namespace.clone().into(),
                request.writer_epoch.into(),
            ],
        ))
        .await?;
        let row = txn
            .query_one_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "SELECT sequence, epoch, txid_current() AS transaction_id \
             FROM mst2_namespace_seq WHERE namespace = $1 FOR UPDATE",
                [request.namespace.clone().into()],
            ))
            .await?
            .ok_or_else(|| PublicationReceiptError::Integrity("namespace row missing".into()))?;
        let sequence: i64 = row.try_get("", "sequence")?;
        let epoch: i64 = row.try_get("", "epoch")?;
        if sequence < 0 || epoch <= 0 {
            return Err(PublicationReceiptError::Integrity(
                "namespace publication state is invalid".into(),
            ));
        }
        if request.writer_epoch < epoch {
            record_writer_epoch_fenced(
                &request.namespace,
                request.writer_epoch,
                epoch,
                "begin_publication",
            );
            return Err(PublicationReceiptError::Conflict(format!(
                "WriterEpochFenced: writer epoch is fenced ({} < namespace epoch {} for {})",
                request.writer_epoch, epoch, request.namespace
            )));
        }
        if let Some(existing) = find_committed_operation(txn, &request.operation_id).await? {
            if let RecordedOperation::Publication(receipt) = &existing {
                self.validate_native_historical_receipt_in_txn(txn, receipt)
                    .await?;
            }
            return validate_committed_operation(txn, &request, existing).await;
        }
        reject_legacy_queue_receipt(
            txn,
            request.legacy_operation_id.as_deref(),
            &request.namespace,
        )
        .await?;
        Ok(PublicationPreparation::Prepared(PreparedPublication {
            request,
            sequence,
            observed_epoch: epoch,
            transaction_id: row.try_get("", "transaction_id")?,
        }))
    }

    /// Finalize only the request reserved before this transaction's business writes.
    pub(crate) async fn record_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        prepared: PreparedPublication,
        old_oid: &str,
        new_oid: &str,
    ) -> Result<CommittedPublication, PublicationReceiptError> {
        let request = prepared.request;
        if request.is_noop {
            return Err(PublicationReceiptError::Integrity(
                "no-op requests do not publish".into(),
            ));
        }
        let row = txn
            .query_one_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "UPDATE mst2_namespace_seq SET sequence = sequence + 1, epoch = GREATEST(epoch, $5) \
             WHERE namespace = $1 AND sequence = $2 AND epoch = $3 AND epoch <= $5 AND txid_current() = $4 \
             RETURNING sequence",
                [
                    request.namespace.clone().into(),
                    prepared.sequence.into(),
                    prepared.observed_epoch.into(),
                    prepared.transaction_id.into(),
                    request.writer_epoch.into(),
                ],
            ))
            .await?
            .ok_or_else(|| {
                PublicationReceiptError::Conflict(
                    "publication reservation is stale or belongs to another transaction".into(),
                )
            })?;
        let sequence: i64 = row.try_get("", "sequence")?;
        let now = chrono::Utc::now().fixed_offset();
        let receipt = mst2_publication::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            operation_id: Set(request.operation_id.clone()),
            namespace: Set(request.namespace.clone()),
            sequence: Set(sequence),
            old_oid: Set(old_oid.to_owned()),
            new_oid: Set(new_oid.to_owned()),
            writer_epoch: Set(request.writer_epoch),
            writer_kind: Set(request.writer_kind),
            request_digest: Set(Some(request.request_digest)),
            request_digest_version: Set(Some(REQUEST_DIGEST_VERSION)),
            native_certificate_version: Set(None),
            created_at: Set(now),
        }
        .insert(txn)
        .await?;
        #[cfg(all(test, unix))]
        tests::crash_checkpoint("receipt-written");
        let outbox = mst2_publication_outbox::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            operation_id: Set(request.operation_id),
            namespace: Set(request.namespace),
            sequence: Set(sequence),
            state: Set("PENDING".to_owned()),
            created_at: Set(now),
        }
        .insert(txn)
        .await?;
        #[cfg(all(test, unix))]
        tests::crash_checkpoint("outbox-written");
        Ok(CommittedPublication { receipt, outbox })
    }

    pub(crate) async fn record_noop_operation_in_txn(
        &self,
        txn: &DatabaseTransaction,
        prepared: PreparedPublication,
        root_commit: &str,
        root_tree: &str,
        landed_commit_id: &str,
    ) -> Result<mst2_queue_noop_receipt::Model, PublicationReceiptError> {
        let allows_runtime_noop = prepared.request.is_noop
            || matches!(
                prepared.request.writer_kind.as_str(),
                "trunk_attach" | "trunk_detach" | "trunk_merge"
            );
        if !allows_runtime_noop {
            return Err(PublicationReceiptError::Integrity(
                "request is not a trunk push no-op".into(),
            ));
        }
        txn.query_one_raw(Statement::from_sql_and_values(
            txn.get_database_backend(),
            "UPDATE mst2_namespace_seq SET epoch = GREATEST(epoch, $5) \
             WHERE namespace = $1 AND sequence = $2 AND epoch = $3 AND epoch <= $5 AND txid_current() = $4 \
             RETURNING sequence",
            [
                prepared.request.namespace.clone().into(),
                prepared.sequence.into(),
                prepared.observed_epoch.into(),
                prepared.transaction_id.into(),
                prepared.request.writer_epoch.into(),
            ],
        ))
        .await?
        .ok_or_else(|| {
            PublicationReceiptError::Conflict(
                "no-op reservation is stale or belongs to another transaction".into(),
            )
        })?;
        let request = prepared.request;
        let receipt = mst2_queue_noop_receipt::ActiveModel {
            id: sea_orm::ActiveValue::NotSet,
            operation_id: Set(request.operation_id),
            namespace: Set(request.namespace),
            request_digest: Set(request.request_digest),
            request_digest_version: Set(REQUEST_DIGEST_VERSION),
            writer_epoch: Set(request.writer_epoch),
            writer_kind: Set(request.writer_kind),
            observed_sequence: Set(prepared.sequence),
            observed_root_commit: Set(root_commit.to_owned()),
            observed_root_tree: Set(root_tree.to_owned()),
            landed_commit_id: Set(landed_commit_id.to_owned()),
            created_at: Set(chrono::Utc::now().fixed_offset()),
        }
        .insert(txn)
        .await?;
        #[cfg(all(test, unix))]
        tests::crash_checkpoint("noop-receipt-written");
        Ok(receipt)
    }

    pub(crate) async fn has_publication_operation_prefix_in_txn(
        &self,
        txn: &DatabaseTransaction,
        operation_prefix: &str,
    ) -> Result<bool, DbErr> {
        let pattern = format!("{}%", crate::common::utils::escape_like(operation_prefix));
        let row = txn
            .query_one_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "SELECT EXISTS(SELECT 1 FROM mst2_publication WHERE operation_id LIKE $1 ESCAPE '\\') AS found",
                [pattern.into()],
            ))
            .await?;
        Ok(row
            .map(|r| r.try_get::<bool>("", "found"))
            .transpose()?
            .unwrap_or(false))
    }

    pub(crate) async fn current_writer_epoch(
        &self,
        namespace: Option<&str>,
    ) -> Result<i64, PublicationReceiptError> {
        let txn = self.get_connection().begin().await?;
        let epoch = self.current_writer_epoch_in_txn(&txn, namespace).await?;
        txn.commit().await?;
        Ok(epoch)
    }

    pub(super) async fn current_writer_epoch_in_txn(
        &self,
        txn: &DatabaseTransaction,
        namespace: Option<&str>,
    ) -> Result<i64, PublicationReceiptError> {
        if let Some(ns) = namespace {
            mst2_codec::descriptor::validate_scope(ns)
                .map_err(|error| PublicationReceiptError::Integrity(error.to_string()))?;
            let seq_epoch = txn
                .query_one_raw(Statement::from_sql_and_values(
                    txn.get_database_backend(),
                    "SELECT COALESCE(MAX(epoch), 0) AS epoch FROM mst2_namespace_seq WHERE namespace IN ($1, $2)",
                    [ns.to_owned().into(), WRITER_FLOOR.into()],
                ))
                .await?
                .map(|r| r.try_get::<i64>("", "epoch"))
                .transpose()?
                .unwrap_or(0);
            let native_epoch = if ns == "/" {
                txn.query_one_raw(Statement::from_string(
                    txn.get_database_backend(),
                    "SELECT writer_epoch FROM mst2_native_head WHERE namespace = '/'".to_owned(),
                ))
                .await?
                .map(|r| r.try_get::<i64>("", "writer_epoch"))
                .transpose()?
                .unwrap_or(0)
            } else {
                0
            };
            return Ok(seq_epoch.max(native_epoch));
        }

        let ns_max: i64 = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT COALESCE(MAX(epoch), 0) AS max_epoch FROM mst2_namespace_seq".to_owned(),
            ))
            .await?
            .map(|r| r.try_get("", "max_epoch"))
            .transpose()?
            .unwrap_or(0);
        let head_max: i64 = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT COALESCE(MAX(writer_epoch), 0) AS max_epoch FROM mst2_native_head"
                    .to_owned(),
            ))
            .await?
            .map(|r| r.try_get("", "max_epoch"))
            .transpose()?
            .unwrap_or(0);
        let composed_exists: bool = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT to_regclass('mst2_composed_publication') IS NOT NULL AS exists".to_owned(),
            ))
            .await?
            .map(|r| r.try_get("", "exists"))
            .transpose()?
            .unwrap_or(false);
        let composed_max: i64 = if composed_exists {
            txn.query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT COALESCE(MAX(epoch), 0) AS max_epoch FROM mst2_composed_publication"
                    .to_owned(),
            ))
            .await?
            .map(|r| r.try_get("", "max_epoch"))
            .transpose()?
            .unwrap_or(0)
        } else {
            0
        };
        Ok(ns_max.max(head_max).max(composed_max))
    }

    pub(crate) async fn advance_writer_epoch(
        &self,
        target_epoch: Option<i64>,
        namespace: Option<&str>,
    ) -> Result<WriterEpochAdvanceResult, PublicationReceiptError> {
        let txn = self.get_connection().begin().await?;
        let res = self
            .advance_writer_epoch_in_txn(&txn, target_epoch, namespace)
            .await?;
        txn.commit().await?;
        tracing::info!(
            event = "WriterEpochAdvanced",
            previous_epoch = res.previous_epoch,
            new_epoch = res.new_epoch,
            updated_namespaces = res.updated_namespaces,
            native_head_updated = res.native_head_updated,
            namespace = namespace.unwrap_or("*"),
            "advanced MST/2 writer epoch monotonically"
        );
        Ok(res)
    }

    pub(crate) async fn advance_writer_epoch_in_txn(
        &self,
        txn: &DatabaseTransaction,
        target_epoch: Option<i64>,
        namespace: Option<&str>,
    ) -> Result<WriterEpochAdvanceResult, PublicationReceiptError> {
        txn.execute_unprepared("LOCK TABLE mst2_namespace_seq IN EXCLUSIVE MODE")
            .await?;
        txn.execute_unprepared("LOCK TABLE mst2_native_head IN EXCLUSIVE MODE")
            .await?;
        // Epoch one is the startup default even before the first namespace
        // or native head exists. A global advance must fence those writers.
        let current = self.current_writer_epoch_in_txn(txn, namespace).await?;
        let current = if namespace.is_none() {
            current.max(1)
        } else {
            current
        };
        let next = match target_epoch {
            Some(explicit) => {
                if explicit <= 0 {
                    return Err(PublicationReceiptError::Integrity(
                        "target writer epoch must be positive".into(),
                    ));
                }
                if explicit <= current {
                    return Err(PublicationReceiptError::Conflict(format!(
                        "writer epoch advance must be strictly monotonic: target {explicit} <= current {current}"
                    )));
                }
                explicit
            }
            None => current.max(0).checked_add(1).ok_or_else(|| {
                PublicationReceiptError::Integrity("writer epoch overflow".into())
            })?,
        };

        let updated_namespaces = if let Some(ns) = namespace {
            let ns_res = txn
                .execute_raw(Statement::from_sql_and_values(
                    txn.get_database_backend(),
                    "INSERT INTO mst2_namespace_seq (namespace, sequence, epoch) VALUES ($1, 0, $2) \
                     ON CONFLICT (namespace) DO UPDATE SET epoch = GREATEST(mst2_namespace_seq.epoch, EXCLUDED.epoch)",
                    [ns.to_owned().into(), next.into()],
                ))
                .await?;
            ns_res.rows_affected()
        } else {
            txn.execute_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "INSERT INTO mst2_namespace_seq (namespace, sequence, epoch) VALUES ('/', 0, $1) \
                 ON CONFLICT (namespace) DO NOTHING",
                [next.into()],
            ))
            .await?;
            txn.execute_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "INSERT INTO mst2_namespace_seq (namespace, sequence, epoch) VALUES ($1, 0, $2) \
                 ON CONFLICT (namespace) DO UPDATE SET epoch = EXCLUDED.epoch, sequence = 0",
                [WRITER_FLOOR.into(), next.into()],
            ))
            .await?;
            let res = txn
                .execute_raw(Statement::from_sql_and_values(
                    txn.get_database_backend(),
                    "UPDATE mst2_namespace_seq SET epoch = $1 WHERE epoch < $1 AND namespace NOT LIKE '@mst2/%'",
                    [next.into()],
                ))
                .await?;
            res.rows_affected()
        };

        let native_head_updated = if namespace.is_none() || namespace == Some("/") {
            let head_res = txn
                .execute_raw(Statement::from_sql_and_values(
                    txn.get_database_backend(),
                    "UPDATE mst2_native_head SET writer_epoch = $1 WHERE namespace = '/' AND writer_epoch < $1",
                    [next.into()],
                ))
                .await?;
            head_res.rows_affected() > 0
        } else {
            false
        };

        // Composed positions retain the epoch at which they were published.
        Ok(WriterEpochAdvanceResult {
            previous_epoch: current,
            new_epoch: next,
            updated_namespaces,
            native_head_updated,
        })
    }

    /// Resolve (or deterministically allocate) the monotonic publication sequence
    /// for a composed or native [`ScopePublicationIdentity`] (`mst2_composed_publication`).
    pub(crate) async fn resolve_composed_scope(
        &self,
        identity: &crate::ceres::snapshot::scope_identity::ScopePublicationIdentity,
        default_epoch: i64,
    ) -> Result<ComposedPublicationPosition, PublicationReceiptError> {
        use crate::ceres::snapshot::scope_identity::ScopePublicationIdentity;

        match identity {
            ScopePublicationIdentity::Native {
                sequence, epoch, ..
            } => Ok(ComposedPublicationPosition {
                composed_id: identity.identity_digest(),
                sequence: *sequence,
                epoch: *epoch,
            }),
            ScopePublicationIdentity::Composed {
                scope,
                native_sequence,
                ..
            } => {
                let composed_id = identity.identity_digest();
                let composition_json = identity.canonical_composition_json();
                const COMPOSED_ALLOCATOR_NS: &str = "/__composed_scope__";
                // A concurrent first resolve of this composition can commit its row
                // after the lookup below; the second pass then reads that row.
                for _ in 0..2 {
                    let txn = self.get_connection().begin().await?;
                    if let Some(existing) = txn
                        .query_one_raw(Statement::from_sql_and_values(
                            txn.get_database_backend(),
                            "SELECT scope, composition_json, sequence, epoch FROM mst2_composed_publication WHERE composed_id = $1 FOR UPDATE",
                            [composed_id.clone().into()],
                        ))
                        .await?
                    {
                        let existing_scope: String = existing.try_get("", "scope")?;
                        let existing_json: serde_json::Value =
                            existing.try_get("", "composition_json")?;
                        let seq: i64 = existing.try_get("", "sequence")?;
                        let epoch: i64 = existing.try_get("", "epoch")?;
                        if existing_scope != *scope || existing_json != composition_json {
                            return Err(PublicationReceiptError::Integrity(
                                "composed publication identity collision".into(),
                            ));
                        }
                        txn.commit().await?;
                        return Ok(ComposedPublicationPosition {
                            composed_id,
                            sequence: seq,
                            epoch,
                        });
                    }

                    txn.execute_raw(Statement::from_sql_and_values(
                        txn.get_database_backend(),
                        "INSERT INTO mst2_namespace_seq (namespace, sequence, epoch) VALUES ($1, 0, $2) \
                         ON CONFLICT (namespace) DO NOTHING",
                        [COMPOSED_ALLOCATOR_NS.into(), default_epoch.max(1).into()],
                    ))
                    .await?;
                    let alloc = txn
                        .query_one_raw(Statement::from_sql_and_values(
                            txn.get_database_backend(),
                            "UPDATE mst2_namespace_seq SET sequence = GREATEST(sequence, $2) + 1 \
                             WHERE namespace = $1 RETURNING sequence, epoch",
                            [
                                COMPOSED_ALLOCATOR_NS.into(),
                                (*native_sequence).max(0).into(),
                            ],
                        ))
                        .await?
                        .ok_or_else(|| {
                            PublicationReceiptError::Integrity(
                                "composed publication allocator row missing".into(),
                            )
                        })?;
                    let seq: i64 = alloc.try_get("", "sequence")?;
                    let epoch: i64 = alloc.try_get("", "epoch")?;
                    let inserted = txn
                        .query_one_raw(Statement::from_sql_and_values(
                            txn.get_database_backend(),
                            "INSERT INTO mst2_composed_publication (composed_id, scope, composition_json, sequence, epoch) \
                             VALUES ($1, $2, $3, $4, $5) ON CONFLICT (composed_id) DO NOTHING RETURNING composed_id",
                            [
                                composed_id.clone().into(),
                                scope.clone().into(),
                                composition_json.clone().into(),
                                seq.into(),
                                epoch.into(),
                            ],
                        ))
                        .await?;
                    if inserted.is_some() {
                        txn.commit().await?;
                        return Ok(ComposedPublicationPosition {
                            composed_id,
                            sequence: seq,
                            epoch,
                        });
                    }
                    // Another resolve inserted the row first: undo this allocation.
                    txn.rollback().await?;
                }
                Err(PublicationReceiptError::Integrity(
                    "composed publication row is missing after a concurrent allocation".into(),
                ))
            }
        }
    }

    #[cfg(test)]
    pub(crate) async fn record_test_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        operation_id: &str,
        namespace: &str,
        old: &str,
        new: &str,
        writer_kind: &str,
    ) -> Result<i64, PublicationReceiptError> {
        let request = PublicationRequest::for_test(operation_id, namespace, old, new, writer_kind);
        let committed = match self.begin_publication_in_txn(txn, request).await? {
            PublicationPreparation::AlreadyCommitted(committed) => committed,
            PublicationPreparation::AlreadyCommittedNoop(_) => {
                return Err(PublicationReceiptError::Integrity(
                    "test publication replayed a no-op".into(),
                ));
            }
            PublicationPreparation::Prepared(prepared) => {
                self.record_publication_in_txn(txn, prepared, old, new)
                    .await?
            }
        };
        Ok(committed.receipt.sequence)
    }
}

#[cfg(test)]
#[path = "mst2_publication_tests.rs"]
mod tests;
