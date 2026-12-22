//! Native `/` publication certificates; origin path receipts retain their v1 identity.

use git_internal::hash::{ObjectHash, get_hash_kind};
use sea_orm::{
    ActiveModelTrait, ActiveValue::Set, ColumnTrait, ConnectionTrait, DatabaseTransaction,
    EntityTrait, QueryFilter, QueryResult, QuerySelect, Statement, TransactionTrait,
};

use crate::{
    callisto::{
        mega_refs, mst2_native_publication, mst2_publication, push_queue,
        sea_orm_active_enums::PushQueueKindEnum,
    },
    common::utils::MEGA_BRANCH_NAME,
    jupiter::storage::{
        base_storage::StorageConnector,
        mono_storage::MonoStorage,
        mst2_publication_storage::{
            CommittedPublication, PublicationReceiptError, record_writer_epoch_fenced,
        },
        push_queue_storage::PushQueueStorage,
    },
};

pub(crate) fn is_supported_native_writer_kind(kind: &str) -> bool {
    matches!(
        kind,
        "trunk_push" | "trunk_merge" | "trunk_attach" | "trunk_detach" | "maintenance"
    )
}

fn native_writer_kind_for_queue(
    row: &push_queue::Model,
) -> Result<&'static str, PublicationReceiptError> {
    match row.kind {
        PushQueueKindEnum::Push => Ok("trunk_push"),
        PushQueueKindEnum::Merge => Ok("trunk_merge"),
        PushQueueKindEnum::Attach => {
            if row.payload.get("op").and_then(serde_json::Value::as_str) == Some("detach") {
                Ok("trunk_detach")
            } else {
                Ok("trunk_attach")
            }
        }
    }
}

// Used by both ordinary reads and the single UPDATE that captures a B2.5 token.
pub(crate) const NATIVE_OBSERVATION_CTES: &str = r#"
    native_roots AS (
      SELECT count(*)::bigint AS root_count,
             max(ref_commit_hash) AS root_commit, max(ref_tree_hash) AS root_tree
        FROM mega_refs WHERE path = '/' AND ref_name = $1 AND is_cl = false
    ), native_observation AS (
      SELECT roots.*, h.instance_id, h.sequence, h.writer_epoch, h.state,
             h.root_commit AS head_commit, h.root_tree AS head_tree,
             h.certificate_receipt_id,
             c.receipt_id AS certificate_id, c.namespace AS certificate_namespace,
             c.instance_id AS certificate_instance, c.sequence AS certificate_sequence,
             c.writer_epoch AS certificate_epoch,
             c.old_root_commit AS certificate_old_commit,
             c.root_commit AS certificate_commit, c.root_tree AS certificate_tree,
             c.origin_path, c.origin_ref, c.old_path_commit, c.path_commit,
             r.id AS receipt_id, r.namespace AS receipt_namespace,
             r.sequence AS receipt_sequence, r.operation_id,
             r.old_oid, r.new_oid, r.writer_epoch AS receipt_epoch, r.writer_kind,
             r.request_digest, r.request_digest_version, r.native_certificate_version,
             o.id AS outbox_id, o.namespace AS outbox_namespace, o.sequence AS outbox_sequence
        FROM native_roots roots
        LEFT JOIN mst2_native_head h ON h.namespace = '/'
        LEFT JOIN mst2_native_publication c ON c.receipt_id = h.certificate_receipt_id
        LEFT JOIN mst2_publication r ON r.id = c.receipt_id
        LEFT JOIN mst2_publication_outbox o ON o.operation_id = r.operation_id
    )
"#;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct NativeRoot {
    pub(crate) commit: String,
    pub(crate) tree: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct NativePublicationToken {
    pub(crate) sequence: i64,
    pub(crate) epoch: i64,
    pub(crate) certificate: Option<i64>,
}

#[derive(Clone, Debug)]
pub(crate) struct NativePublicationHead {
    pub(crate) root: NativeRoot,
    pub(crate) instance_id: String,
    pub(crate) token: NativePublicationToken,
    pub(crate) certificate_epoch: Option<i64>,
    ready: bool,
}

impl NativePublicationHead {
    /// Epoch recorded on the active native certificate/receipt when present;
    /// otherwise falls back to the head's writer fencing epoch.
    pub(crate) fn publication_writer_epoch(&self) -> i64 {
        self.certificate_epoch.unwrap_or(self.token.epoch)
    }
}

#[derive(Clone, Debug)]
pub(crate) struct NativeObservation {
    pub(crate) root: Option<NativeRoot>,
    pub(crate) head: Option<NativePublicationHead>,
}

#[derive(Debug)]
pub(crate) struct PreparedNativePublication {
    head: NativePublicationHead,
    path: String,
    old_path: Option<NativeRoot>,
    writer_kind: String,
    writer_epoch: i64,
    allow_missing_path_ref: bool,
    transaction_id: i64,
}

#[derive(Debug)]
pub(crate) struct PreparedMaintenanceMutation {
    old_root: NativeRoot,
    new_root: NativeRoot,
    publication: Option<crate::jupiter::storage::mst2_publication_storage::PreparedPublication>,
    native: Option<PreparedNativePublication>,
}

fn integrity(message: &str) -> PublicationReceiptError {
    PublicationReceiptError::Integrity(message.to_owned())
}

fn canonical_instance(instance: &str) -> Result<String, PublicationReceiptError> {
    uuid::Uuid::parse_str(instance)
        .map(|id| id.to_string())
        .map_err(|_| integrity("invalid native deployment instance"))
}

fn validate_root(root: &NativeRoot) -> Result<(), PublicationReceiptError> {
    for oid in [&root.commit, &root.tree] {
        ObjectHash::from_hex_for_kind(get_hash_kind(), oid)
            .map_err(|_| integrity("invalid native object identity"))?;
    }
    Ok(())
}

pub(crate) fn decode_native_observation(
    row: &QueryResult,
) -> Result<NativeObservation, PublicationReceiptError> {
    let root_count: i64 = row.try_get("", "root_count")?;
    if !(0..=1).contains(&root_count) {
        return Err(integrity("native root is ambiguous"));
    }
    let root = if root_count == 1 {
        let root = NativeRoot {
            commit: row.try_get("", "root_commit")?,
            tree: row.try_get("", "root_tree")?,
        };
        validate_root(&root)?;
        Some(root)
    } else {
        None
    };
    let instance: Option<String> = row.try_get("", "instance_id")?;
    let Some(instance_id) = instance else {
        return Ok(NativeObservation { root, head: None });
    };
    if canonical_instance(&instance_id)? != instance_id {
        return Err(integrity("native head instance is not canonical"));
    }
    let head_root = NativeRoot {
        commit: row.try_get("", "head_commit")?,
        tree: row.try_get("", "head_tree")?,
    };
    validate_root(&head_root)?;
    if root.as_ref() != Some(&head_root) {
        return Err(integrity("native root bypassed its publication head"));
    }
    let token = NativePublicationToken {
        sequence: row.try_get("", "sequence")?,
        epoch: row.try_get("", "writer_epoch")?,
        certificate: row.try_get("", "certificate_receipt_id")?,
    };
    if token.sequence < 0 || token.epoch <= 0 {
        return Err(PublicationReceiptError::Conflict(
            "native writer epoch is fenced".into(),
        ));
    }
    let state: String = row.try_get("", "state")?;
    let mut observed_cert_epoch = None;
    let ready = match state.as_str() {
        "INITIALIZING" if token.certificate.is_none() => false,
        "READY" if token.certificate.is_some() => {
            let certificate_id: Option<i64> = row.try_get("", "certificate_id")?;
            let receipt_id: Option<i64> = row.try_get("", "receipt_id")?;
            let certificate_sequence: Option<i64> = row.try_get("", "certificate_sequence")?;
            let certificate_epoch: Option<i64> = row.try_get("", "certificate_epoch")?;
            let certificate_namespace: Option<String> = row.try_get("", "certificate_namespace")?;
            let certificate_instance: Option<String> = row.try_get("", "certificate_instance")?;
            let certificate_commit: Option<String> = row.try_get("", "certificate_commit")?;
            let certificate_tree: Option<String> = row.try_get("", "certificate_tree")?;
            let marker: Option<i32> = row.try_get("", "native_certificate_version")?;
            let version: Option<i32> = row.try_get("", "request_digest_version")?;
            let digest: Option<String> = row.try_get("", "request_digest")?;
            let writer_kind: Option<String> = row.try_get("", "writer_kind")?;
            let receipt_epoch: Option<i64> = row.try_get("", "receipt_epoch")?;
            let origin_path: Option<String> = row.try_get("", "origin_path")?;
            let origin_ref: Option<String> = row.try_get("", "origin_ref")?;
            let receipt_namespace: Option<String> = row.try_get("", "receipt_namespace")?;
            let old_oid: Option<String> = row.try_get("", "old_oid")?;
            let old_root: Option<String> = row.try_get("", "certificate_old_commit")?;
            let new_oid: Option<String> = row.try_get("", "new_oid")?;
            let path_commit: Option<String> = row.try_get("", "path_commit")?;
            let old_path: Option<String> = row.try_get("", "old_path_commit")?;
            let outbox: Option<i64> = row.try_get("", "outbox_id")?;
            let outbox_namespace: Option<String> = row.try_get("", "outbox_namespace")?;
            let outbox_sequence: Option<i64> = row.try_get("", "outbox_sequence")?;
            let receipt_sequence: Option<i64> = row.try_get("", "receipt_sequence")?;
            let digest_valid = digest.as_deref().is_some_and(|value| {
                value.len() == 71
                    && value.starts_with("sha256:")
                    && value[7..]
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            });
            if certificate_id != token.certificate
                || receipt_id != token.certificate
                || certificate_sequence != Some(token.sequence)
                || certificate_epoch.is_none_or(|e| e <= 0 || e > token.epoch)
                || certificate_namespace.as_deref() != Some("/")
                || certificate_instance.as_deref() != Some(instance_id.as_str())
                || certificate_commit.as_deref() != Some(head_root.commit.as_str())
                || certificate_tree.as_deref() != Some(head_root.tree.as_str())
                || marker != Some(1)
                || version != Some(1)
                || !digest_valid
                || !writer_kind
                    .as_deref()
                    .is_some_and(is_supported_native_writer_kind)
                || receipt_epoch != certificate_epoch
                || origin_ref.as_deref() != Some(MEGA_BRANCH_NAME)
                || origin_path.is_none()
                || origin_path != receipt_namespace
                || new_oid.is_none()
                || new_oid != path_commit
                || old_oid.is_none()
                || old_oid != old_root
                || old_path == path_commit
                || outbox.is_none()
                || outbox_namespace != receipt_namespace
                || outbox_sequence != receipt_sequence
            {
                return Err(integrity(
                    "native publication association is incomplete or inconsistent",
                ));
            }
            observed_cert_epoch = certificate_epoch;
            true
        }
        _ => return Err(integrity("invalid native head state")),
    };
    Ok(NativeObservation {
        root,
        head: Some(NativePublicationHead {
            root: head_root,
            instance_id,
            token,
            certificate_epoch: observed_cert_epoch,
            ready,
        }),
    })
}

pub(crate) async fn observe<C: ConnectionTrait>(
    connection: &C,
) -> Result<NativeObservation, PublicationReceiptError> {
    let rows = connection
        .query_all_raw(Statement::from_sql_and_values(
            connection.get_database_backend(),
            format!("WITH {NATIVE_OBSERVATION_CTES} SELECT * FROM native_observation"),
            [MEGA_BRANCH_NAME.into()],
        ))
        .await?;
    if rows.len() != 1 {
        return Err(integrity("ambiguous native publication observation"));
    }
    decode_native_observation(&rows[0])
}

async fn selected_ref<C: ConnectionTrait>(
    connection: &C,
    path: &str,
) -> Result<Option<NativeRoot>, PublicationReceiptError> {
    let refs = mega_refs::Entity::find()
        .filter(mega_refs::Column::Path.eq(path))
        .filter(mega_refs::Column::RefName.eq(MEGA_BRANCH_NAME))
        .filter(mega_refs::Column::IsCl.eq(false))
        .all(connection)
        .await?;
    match refs.as_slice() {
        [] => Ok(None),
        [row] => {
            let root = NativeRoot {
                commit: row.ref_commit_hash.clone(),
                tree: row.ref_tree_hash.clone(),
            };
            validate_root(&root)?;
            Ok(Some(root))
        }
        _ => Err(integrity("selected native ref is ambiguous")),
    }
}

impl MonoStorage {
    pub(crate) async fn read_native_publication_head(
        &self,
        instance: &str,
    ) -> Result<NativePublicationHead, PublicationReceiptError> {
        Self::read_native_publication_head_from(self.get_connection(), instance).await
    }

    pub(crate) async fn read_native_publication_head_from<C: ConnectionTrait>(
        connection: &C,
        instance: &str,
    ) -> Result<NativePublicationHead, PublicationReceiptError> {
        let observation = observe(connection).await?;
        let head = observation
            .head
            .ok_or_else(|| integrity("native publication is not initialized"))?;
        if !head.ready {
            return Err(integrity("native publication is not ready"));
        }
        if head.instance_id != canonical_instance(instance)? {
            return Err(integrity("native instance changed"));
        }
        Ok(head)
    }

    /// The command confirms stopped writers; this transaction checks the
    /// paused admission gate, drained queue and exact native root.
    pub(crate) async fn initialize_native_publication_for_maintenance(
        &self,
        instance: &str,
        expected_root: &NativeRoot,
    ) -> Result<(), PublicationReceiptError> {
        self.initialize_native_publication_for_maintenance_at_epoch(
            instance,
            expected_root,
            self.mst2_writer_epoch(),
        )
        .await
    }

    pub(crate) async fn initialize_native_publication_for_maintenance_at_epoch(
        &self,
        instance: &str,
        expected_root: &NativeRoot,
        writer_epoch: i64,
    ) -> Result<(), PublicationReceiptError> {
        let instance = canonical_instance(instance)?;
        if writer_epoch <= 0 {
            return Err(integrity("writer epoch must be positive"));
        }
        if uuid::Uuid::parse_str(&instance).is_ok_and(|id| id.is_nil()) {
            return Err(integrity("native deployment instance must not be nil"));
        }
        for oid in [&expected_root.commit, &expected_root.tree] {
            if oid.len() != 40
                || !oid
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            {
                return Err(integrity(
                    "maintenance requires canonical SHA-1 root identities",
                ));
            }
        }
        let txn = self.get_connection().begin().await?;
        if !PushQueueStorage::try_mono_write_lock(&txn)
            .await
            .map_err(|error| integrity(&error.to_string()))?
        {
            return Err(PublicationReceiptError::Conflict(
                "native initialization refused while a writer holds the mono write lock".into(),
            ));
        }
        let control = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT paused, hard_stopped FROM queue_control WHERE id=1 FOR UPDATE NOWAIT"
                    .to_owned(),
            ))
            .await?
            .ok_or_else(|| {
                integrity(
                    "queue_control row missing; maintenance cannot establish admission exclusion",
                )
            })?;
        if !control.try_get::<bool>("", "paused")? {
            return Err(integrity(
                "queue admission must be paused before native initialization",
            ));
        }
        if control.try_get::<bool>("", "hard_stopped")? {
            return Err(integrity(
                "hard-stopped queue must be investigated before native initialization",
            ));
        }
        let history = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT EXISTS(SELECT 1 FROM mst2_native_publication) OR \
                 EXISTS(SELECT 1 FROM mst2_publication WHERE native_certificate_version IS NOT NULL) AS present"
                    .to_owned(),
            ))
            .await?
            .ok_or_else(|| integrity("native history observation missing"))?;
        if history.try_get::<bool>("", "present")? {
            txn.rollback().await?;
            return Err(integrity(
                "native publication history exists; initialization cannot repair or replace it",
            ));
        }
        let objects = txn
            .query_one_raw(Statement::from_sql_and_values(
                txn.get_database_backend(),
                "SELECT (SELECT count(*) FROM mega_commit WHERE commit_id=$1) AS commits, \
                 (SELECT max(tree) FROM mega_commit WHERE commit_id=$1) AS commit_tree, \
                 (SELECT count(*) FROM mega_tree WHERE tree_id=$2) AS trees",
                [
                    expected_root.commit.clone().into(),
                    expected_root.tree.clone().into(),
                ],
            ))
            .await?
            .ok_or_else(|| integrity("native object observation missing"))?;
        if objects.try_get::<i64>("", "commits")? != 1
            || objects
                .try_get::<Option<String>>("", "commit_tree")?
                .as_deref()
                != Some(expected_root.tree.as_str())
            || objects.try_get::<i64>("", "trees")? != 1
        {
            return Err(integrity(
                "native root requires a unique stored commit with the expected tree and a unique stored tree",
            ));
        }
        self.initialize_native_publication_in_txn(
            &txn,
            &instance,
            Some(expected_root),
            writer_epoch,
        )
        .await?;
        txn.commit().await?;
        Ok(())
    }

    #[cfg(test)]
    pub(crate) async fn initialize_native_publication(
        &self,
        instance: &str,
    ) -> Result<(), PublicationReceiptError> {
        let instance = canonical_instance(instance)?;
        let txn = self.get_connection().begin().await?;
        PushQueueStorage::acquire_mono_write_lock(&txn)
            .await
            .map_err(|error| integrity(&error.to_string()))?;
        txn.execute_unprepared("SELECT id FROM queue_control WHERE id=1 FOR UPDATE")
            .await?;
        self.initialize_native_publication_in_txn(&txn, &instance, None, self.mst2_writer_epoch())
            .await?;
        txn.commit().await?;
        Ok(())
    }

    async fn initialize_native_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        instance: &str,
        expected_root: Option<&NativeRoot>,
        writer_epoch: i64,
    ) -> Result<(), PublicationReceiptError> {
        let observation = observe(txn).await?;
        if observation.head.is_some() {
            return Err(integrity("native head already initialized"));
        }
        let root = observation
            .root
            .ok_or_else(|| integrity("native root missing"))?;
        if expected_root.is_some_and(|expected| *expected != root) {
            return Err(PublicationReceiptError::Conflict(
                "native root differs from the maintenance command's expected commit/tree".into(),
            ));
        }
        let row = txn.query_one_raw(Statement::from_string(txn.get_database_backend(),
            "SELECT count(*)::bigint AS active FROM push_queue WHERE status IN ('Queued', 'Running')".to_owned())).await?
            .ok_or_else(|| integrity("queue observation missing"))?;
        if row.try_get::<i64>("", "active")? != 0 {
            return Err(integrity(
                "queue must be drained before native initialization",
            ));
        }
        let row = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                r#"
          SELECT min(sequence) AS minimum, max(sequence) AS maximum FROM (
            SELECT sequence FROM mst2_namespace_seq UNION ALL SELECT sequence FROM mst2_publication
            UNION ALL SELECT observed_sequence AS sequence FROM mst2_queue_noop_receipt
          ) counters
        "#
                .to_owned(),
            ))
            .await?
            .ok_or_else(|| integrity("native sequence floor missing"))?;
        let minimum: Option<i64> = row.try_get("", "minimum")?;
        let floor = row.try_get::<Option<i64>>("", "maximum")?.unwrap_or(0);
        if minimum.is_some_and(|value| value < 0) || floor == i64::MAX {
            return Err(integrity("native sequence floor is invalid or exhausted"));
        }
        txn.execute_raw(Statement::from_sql_and_values(txn.get_database_backend(),
            "INSERT INTO mst2_native_head (namespace, instance_id, sequence, writer_epoch, root_commit, root_tree, state) \
             VALUES ('/', $1, $2, $3, $4, $5, 'INITIALIZING')",
            [instance.into(), floor.into(), writer_epoch.into(), root.commit.into(), root.tree.into()],
        )).await?;
        Ok(())
    }

    pub(crate) async fn reserve_native_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        queue: &push_queue::Model,
        instance: &str,
    ) -> Result<PreparedNativePublication, PublicationReceiptError> {
        self.reserve_native_publication_with_epoch_in_txn(
            txn,
            queue,
            instance,
            self.mst2_writer_epoch(),
        )
        .await
    }

    pub(crate) async fn reserve_native_publication_with_epoch_in_txn(
        &self,
        txn: &DatabaseTransaction,
        queue: &push_queue::Model,
        instance: &str,
        writer_epoch: i64,
    ) -> Result<PreparedNativePublication, PublicationReceiptError> {
        if writer_epoch <= 0 {
            return Err(integrity("native writer epoch must be positive"));
        }
        let writer_kind = native_writer_kind_for_queue(queue)?.to_owned();
        let allow_missing_path_ref =
            matches!(writer_kind.as_str(), "trunk_attach" | "trunk_detach");
        let owner = txn.query_one_raw(Statement::from_string(txn.get_database_backend(),
            "SELECT txid_current() AS owner FROM mst2_native_head WHERE namespace = '/' FOR UPDATE".to_owned()))
            .await?.ok_or_else(|| integrity("native publication is not initialized"))?;
        let observation = observe(txn).await?;
        let head = observation
            .head
            .ok_or_else(|| integrity("native publication is not initialized"))?;
        if head.instance_id != canonical_instance(instance)? {
            return Err(integrity("native instance changed"));
        }
        if writer_epoch < head.token.epoch {
            record_writer_epoch_fenced(
                "/",
                writer_epoch,
                head.token.epoch,
                "reserve_native_publication",
            );
            return Err(PublicationReceiptError::Conflict(format!(
                "WriterEpochFenced: native writer epoch is fenced ({} < head epoch {})",
                writer_epoch, head.token.epoch
            )));
        }
        if queue.expected_native_sequence != Some(head.token.sequence)
            || queue.expected_native_epoch != Some(head.token.epoch)
            || queue.expected_native_certificate != head.token.certificate
            || queue.expected_commit_hash.as_deref() != Some(head.root.commit.as_str())
            || queue.expected_tree_hash.as_deref() != Some(head.root.tree.as_str())
        {
            return Err(PublicationReceiptError::Conflict(
                "claimed native publication token is stale or missing".into(),
            ));
        }
        let old_path = if allow_missing_path_ref {
            None
        } else {
            selected_ref(txn, &queue.path).await?
        };
        Ok(PreparedNativePublication {
            head,
            path: queue.path.clone(),
            old_path,
            writer_kind,
            writer_epoch,
            allow_missing_path_ref,
            transaction_id: owner.try_get("", "owner")?,
        })
    }

    async fn check_native_reservation(
        &self,
        txn: &DatabaseTransaction,
        prepared: &PreparedNativePublication,
    ) -> Result<(), PublicationReceiptError> {
        let row = txn.query_one_raw(Statement::from_sql_and_values(txn.get_database_backend(),
            "SELECT sequence FROM mst2_native_head WHERE namespace = '/' AND sequence = $1 AND writer_epoch = $2 \
             AND certificate_receipt_id IS NOT DISTINCT FROM $3 AND root_commit = $4 AND root_tree = $5 \
             AND txid_current() = $6 FOR UPDATE",
            [prepared.head.token.sequence.into(), prepared.head.token.epoch.into(), prepared.head.token.certificate.into(),
             prepared.head.root.commit.clone().into(), prepared.head.root.tree.clone().into(), prepared.transaction_id.into()],
        )).await?;
        if row.is_none() {
            return Err(PublicationReceiptError::Conflict(
                "native reservation is stale or belongs to another transaction".into(),
            ));
        }
        Ok(())
    }

    pub(crate) async fn finish_native_noop_in_txn(
        &self,
        txn: &DatabaseTransaction,
        prepared: PreparedNativePublication,
    ) -> Result<(), PublicationReceiptError> {
        self.check_native_reservation(txn, &prepared).await?;
        if selected_ref(txn, "/").await?.as_ref() != Some(&prepared.head.root) {
            return Err(integrity("native no-op changed selected refs"));
        }
        if !prepared.allow_missing_path_ref
            && selected_ref(txn, &prepared.path).await? != prepared.old_path
        {
            return Err(integrity("native no-op changed selected refs"));
        }
        Ok(())
    }

    pub(crate) async fn record_native_publication_in_txn(
        &self,
        txn: &DatabaseTransaction,
        prepared: PreparedNativePublication,
        committed: &CommittedPublication,
    ) -> Result<(), PublicationReceiptError> {
        self.check_native_reservation(txn, &prepared).await?;
        let root = selected_ref(txn, "/")
            .await?
            .ok_or_else(|| integrity("published native root missing"))?;
        let path = if prepared.allow_missing_path_ref {
            if root == prepared.head.root {
                return Err(integrity("native attach/detach did not change root"));
            }
            root.clone()
        } else {
            selected_ref(txn, &prepared.path)
                .await?
                .ok_or_else(|| integrity("published native path missing"))?
        };
        if prepared
            .old_path
            .as_ref()
            .is_some_and(|old| old.commit == path.commit)
            || committed.receipt.namespace != prepared.path
            || committed.receipt.new_oid != path.commit
            || committed.receipt.old_oid != prepared.head.root.commit
            || committed.receipt.writer_kind != prepared.writer_kind
            || committed.receipt.writer_epoch != prepared.writer_epoch
            || committed.receipt.native_certificate_version.is_some()
            || committed.outbox.operation_id != committed.receipt.operation_id
            || committed.outbox.namespace != committed.receipt.namespace
            || committed.outbox.sequence != committed.receipt.sequence
        {
            return Err(integrity(
                "operation did not change its selected native ref",
            ));
        }
        if !prepared.allow_missing_path_ref {
            let resolved_path_tree = self
                .resolve_path_tree_hash_in_txn(&root.tree, &prepared.path, txn)
                .await
                .map_err(|_| integrity("native path tree lookup failed"))?
                .ok_or_else(|| integrity("native path tree is not materialized"))?;
            if resolved_path_tree != path.tree {
                return Err(integrity("native path tree does not match selected ref"));
            }
        }
        let next = prepared
            .head
            .token
            .sequence
            .checked_add(1)
            .ok_or_else(|| integrity("native sequence exhausted"))?;
        let marked = txn.execute_raw(Statement::from_sql_and_values(txn.get_database_backend(),
            "UPDATE mst2_publication SET native_certificate_version = 1 WHERE id = $1 AND native_certificate_version IS NULL",
            [committed.receipt.id.into()],
        )).await?;
        if marked.rows_affected() != 1 {
            return Err(integrity("native receipt marker changed"));
        }
        mst2_native_publication::ActiveModel {
            receipt_id: Set(committed.receipt.id),
            namespace: Set("/".to_owned()),
            instance_id: Set(prepared.head.instance_id),
            sequence: Set(next),
            writer_epoch: Set(prepared.writer_epoch),
            old_root_commit: Set(prepared.head.root.commit.clone()),
            old_root_tree: Set(prepared.head.root.tree.clone()),
            root_commit: Set(root.commit.clone()),
            root_tree: Set(root.tree.clone()),
            origin_path: Set(prepared.path),
            origin_ref: Set(MEGA_BRANCH_NAME.to_owned()),
            old_path_commit: Set(prepared.old_path.as_ref().map(|old| old.commit.clone())),
            old_path_tree: Set(prepared.old_path.map(|old| old.tree)),
            path_commit: Set(path.commit),
            path_tree: Set(path.tree),
        }
        .insert(txn)
        .await?;
        #[cfg(all(test, unix))]
        tests::crash_checkpoint("native-certificate-written");
        let updated = txn.execute_raw(Statement::from_sql_and_values(txn.get_database_backend(),
            "UPDATE mst2_native_head SET sequence = $1, writer_epoch = GREATEST(writer_epoch, $11), \
             root_commit = $2, root_tree = $3, state = 'READY', certificate_receipt_id = $4 \
             WHERE namespace = '/' AND sequence = $5 AND writer_epoch = $6 \
             AND certificate_receipt_id IS NOT DISTINCT FROM $7 AND root_commit = $8 AND root_tree = $9 AND txid_current() = $10",
            [next.into(), root.commit.into(), root.tree.into(), committed.receipt.id.into(), prepared.head.token.sequence.into(),
             prepared.head.token.epoch.into(), prepared.head.token.certificate.into(), prepared.head.root.commit.into(),
             prepared.head.root.tree.into(), prepared.transaction_id.into(), prepared.writer_epoch.into()],
        )).await?;
        if updated.rows_affected() != 1 {
            return Err(PublicationReceiptError::Conflict(
                "native head CAS failed".into(),
            ));
        }
        #[cfg(all(test, unix))]
        tests::crash_checkpoint("native-head-written");
        Ok(())
    }

    pub(crate) async fn validate_native_historical_receipt_in_txn(
        &self,
        txn: &DatabaseTransaction,
        receipt: &mst2_publication::Model,
    ) -> Result<(), PublicationReceiptError> {
        match receipt.native_certificate_version {
            None => return Ok(()),
            Some(1) => {}
            _ => return Err(integrity("unsupported native certificate version")),
        }
        let certificate = mst2_native_publication::Entity::find_by_id(receipt.id)
            .one(txn)
            .await?
            .ok_or_else(|| integrity("historical native certificate missing"))?;
        if certificate.namespace != "/"
            || certificate.sequence <= 0
            || certificate.writer_epoch != receipt.writer_epoch
            || certificate.origin_path != receipt.namespace
            || certificate.origin_ref != MEGA_BRANCH_NAME
            || !is_supported_native_writer_kind(&receipt.writer_kind)
            || certificate.old_root_commit != receipt.old_oid
            || certificate.path_commit != receipt.new_oid
            || certificate.old_path_commit.as_ref() == Some(&certificate.path_commit)
            || canonical_instance(&certificate.instance_id)? != certificate.instance_id
        {
            return Err(integrity("historical native certificate identity mismatch"));
        }
        validate_root(&NativeRoot {
            commit: certificate.root_commit,
            tree: certificate.root_tree,
        })?;
        validate_root(&NativeRoot {
            commit: certificate.old_root_commit,
            tree: certificate.old_root_tree,
        })?;
        validate_root(&NativeRoot {
            commit: certificate.path_commit,
            tree: certificate.path_tree,
        })?;
        Ok(())
    }

    /// Callers hold the mono-write advisory lock for the whole transaction.
    /// Serialize resume on the control row and epoch advances on the same
    /// table lock used by publication, before acquiring any native head lock.
    pub(crate) async fn require_maintenance_in_txn(
        &self,
        txn: &DatabaseTransaction,
        maintenance_epoch: i64,
        namespace: Option<&str>,
    ) -> Result<(), PublicationReceiptError> {
        let ctrl = crate::callisto::queue_control::Entity::find_by_id(1)
            .lock_shared()
            .one(txn)
            .await?
            .ok_or_else(|| integrity("queue_control row missing"))?;
        if !ctrl.paused {
            return Err(PublicationReceiptError::Conflict(
                "MST2_MAINTENANCE_NOT_PAUSED: maintenance requires queue_control.paused = true"
                    .into(),
            ));
        }
        txn.execute_unprepared("LOCK TABLE mst2_namespace_seq IN ROW EXCLUSIVE MODE")
            .await?;
        let current = self
            .current_writer_epoch_in_txn(txn, namespace)
            .await?
            .max(1);
        if maintenance_epoch < current {
            record_writer_epoch_fenced(
                namespace.unwrap_or("*"),
                maintenance_epoch,
                current,
                "maintenance",
            );
            return Err(PublicationReceiptError::Conflict(format!(
                "WriterEpochFenced: maintenance writer epoch is fenced ({maintenance_epoch} < current epoch {current})"
            )));
        }
        Ok(())
    }

    /// Reserve a maintenance-mode root mutation (`admin_bootstrap`, `cedar_acl`)
    /// BEFORE `mega_refs` (`path='/'`) is mutated inside `txn`.
    /// Verifies `queue_control.paused = true`, monotonic `maintenance_epoch`,
    /// locks `mst2_native_head FOR UPDATE`, and opens the publication reservation.
    pub(crate) async fn begin_maintenance_root_mutation_in_txn(
        &self,
        txn: &DatabaseTransaction,
        operation_id: &str,
        old_root: &NativeRoot,
        new_root: &NativeRoot,
        instance_id: Option<&str>,
        maintenance_epoch: i64,
    ) -> Result<PreparedMaintenanceMutation, PublicationReceiptError> {
        use crate::jupiter::storage::mst2_publication_storage::{
            PublicationPreparation, PublicationRequest,
        };

        self.require_maintenance_in_txn(txn, maintenance_epoch, Some("/"))
            .await?;
        let owner = txn
            .query_one_raw(Statement::from_string(
                txn.get_database_backend(),
                "SELECT txid_current() AS owner FROM mst2_native_head WHERE namespace = '/' FOR UPDATE"
                    .to_owned(),
            ))
            .await?;
        let request = PublicationRequest::for_writer(
            operation_id,
            "/",
            "maintenance",
            &[
                old_root.commit.as_bytes(),
                old_root.tree.as_bytes(),
                new_root.commit.as_bytes(),
                new_root.tree.as_bytes(),
            ],
            maintenance_epoch,
        )?;
        let publication = match self.begin_publication_in_txn(txn, request).await? {
            PublicationPreparation::AlreadyCommitted(_) => None,
            PublicationPreparation::AlreadyCommittedNoop(_) => {
                return Err(integrity("maintenance operation replayed a no-op"));
            }
            PublicationPreparation::Prepared(prepared) => Some(prepared),
        };
        let native = if publication.is_some()
            && let Some(owner_row) = owner
        {
            let txid: i64 = owner_row.try_get("", "owner")?;
            let head = observe(txn)
                .await?
                .head
                .ok_or_else(|| integrity("native head disappeared"))?;
            if let Some(inst) = instance_id
                && head.instance_id != canonical_instance(inst)?
            {
                return Err(integrity("native instance changed"));
            }
            if maintenance_epoch < head.token.epoch {
                record_writer_epoch_fenced("/", maintenance_epoch, head.token.epoch, "maintenance");
                return Err(PublicationReceiptError::Conflict(format!(
                    "WriterEpochFenced: maintenance writer epoch is fenced ({} < native head epoch {})",
                    maintenance_epoch, head.token.epoch
                )));
            }
            if &head.root != old_root {
                return Err(PublicationReceiptError::Conflict(
                    "native head does not match maintenance baseline".into(),
                ));
            }
            Some(PreparedNativePublication {
                head,
                path: "/".to_owned(),
                old_path: Some(old_root.clone()),
                writer_kind: "maintenance".to_owned(),
                writer_epoch: maintenance_epoch,
                allow_missing_path_ref: false,
                transaction_id: txid,
            })
        } else {
            None
        };
        Ok(PreparedMaintenanceMutation {
            old_root: old_root.clone(),
            new_root: new_root.clone(),
            publication,
            native,
        })
    }

    /// Finalize a reserved maintenance-mode root mutation AFTER `mega_refs` has
    /// moved from `old_root` to `new_root` inside the same `txn`.
    pub(crate) async fn finish_maintenance_root_mutation_in_txn(
        &self,
        txn: &DatabaseTransaction,
        prepared: PreparedMaintenanceMutation,
    ) -> Result<(), PublicationReceiptError> {
        let Some(pub_prep) = prepared.publication else {
            return Ok(());
        };
        let committed = self
            .record_publication_in_txn(
                txn,
                pub_prep,
                &prepared.old_root.commit,
                &prepared.new_root.commit,
            )
            .await?;
        if let Some(native_prep) = prepared.native {
            self.record_native_publication_in_txn(txn, native_prep, &committed)
                .await?;
        }
        Ok(())
    }
}

#[cfg(test)]
#[path = "native_publication_tests.rs"]
mod tests;
